"""Account-bound exceptions, immutable entry risk, losses and execution proof."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from forven.live_pool import admit
from forven.portfolio import pool_lifecycle as life
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from forven.portfolio.ownership import Writer
from forven.portfolio.pool_commands import Command, preview
from forven.portfolio.pool_models import Decision, Settings
from tests.pool_book import book
from tests.pool_fixtures import make_batch
from tests.pool_release import control, proposal, switch


def _offer(c: sqlite3.Connection, w: Writer, a: life.Access, d: Decision) -> Command:
    facts = life.exception_facts(life.get(c, w.account, "S1"), a, d, T + 100, T, 1000)
    p = preview(c, w.account, "op", "exception", a.binding, facts, T, T + 50)
    return Command(request_id="opt-in", preview=p, confirmation=p.digest)


def _exception(s: Settings) -> Settings:
    return s.model_copy(
        update={
            "requests": {
                k: t.model_copy(update={"stage": "exception", "consent_id": "opt-in"})
                for k, t in s.requests.items()
            }
        }
    )


def _cycle(a: life.Access, n: int = 1, dollars: str = "-.5", **kw: Any) -> life.Cycle:
    return life.Cycle(
        **{
            "cycle_id": f"c{n}",
            "binding": a.binding,
            "closed_ms": T + n,
            "units": "1",
            "adverse_usd": 1,
            "net_usd": dollars,
            "cost_usd": ".1",
            "budget_usd": ".2",
            "arrival_known": True,
            "bounded": True,
            "protected": True,
            "intended_exit": True,
            "reconciled": True,
            "telemetry": True,
            **kw,
        }
    )


def _start(**opts: Any) -> tuple[sqlite3.Connection, Writer, life.Access]:
    b, s = make_batch(equity="2000", stage="select", cap=".01")
    c, w, access = book(b, s, **opts)
    switch(c, w, b, proposal(w, b, s, access, automatic_graduation=True))
    control(c, w, b, "resume", T - 1)
    a = access["S1"]
    d = admit(b, s)[0]
    state = life.check_entry(
        c, w, a, d, s.requests[d.intent], b.intents[0], s.routes[0], T, claim=True
    )
    assert state.pinned == D(".25")
    return c, w, a


def test_does_not_escalate_on_withdrawal_or_copy_exception() -> None:
    c, w, a = _start()
    b, s = make_batch(equity="1000", stage="trial", terms={"pinned": ".25"})
    d = admit(b, s)[0]
    assert d.reasons == ("pinned_tier_unavailable",)
    with pytest.raises(Conflict):
        life.check_entry(
            c, w, a, d, s.requests[d.intent], b.intents[0], s.routes[0], T, claim=True
        )
    b, s = make_batch(equity="250", risk=".0052", stage="select")
    with pytest.raises(Conflict):
        _offer(c, w, a, admit(b, s)[0])
    assert life.get(c, w.account, "S1").pinned == D(".25")


def test_exception_concurrent_retries_and_expiry(tmp_path: Path) -> None:
    path = tmp_path / "approval.db"
    b, s = make_batch(equity="250", risk=".0052", stage="select", cap=".01")
    c, w, access = book(b, s, path)
    a = access["S1"]
    d = admit(b, s)[0]
    cmd = _offer(c, w, a, d)
    for who, auth, now in [
        ("other", a, T),
        ("op", a, T + 50),
        ("op", a.model_copy(update={"scope": "alias"}), T),
        ("op", a.model_copy(update={"binding": "v2"}), T),
        ("op", a.model_copy(update={"entry_allowed": False}), T),
    ]:
        with pytest.raises(Conflict):
            life.grant(c, w, who, cmd, auth, d, T + 100, now, 1000)
    c.commit()

    def confirm(_: int) -> int:
        cx = sqlite3.connect(path)
        try:
            with cx:
                cx.execute("BEGIN IMMEDIATE")
                return life.grant(cx, w, "op", cmd, a, d, T + 100, T, 1000).version
        finally:
            cx.close()

    with ThreadPoolExecutor(2) as workers:
        assert list(workers.map(confirm, range(2))) == [1, 1]
    assert c.execute("SELECT COUNT(*) FROM pool_commands").fetchone()[0] == 1
    c.execute("BEGIN IMMEDIATE")
    altered = cmd.preview.model_copy(update={"subject": "copied"})
    with pytest.raises(Conflict, match="idempotency_conflict"):
        life.grant(
            c,
            w,
            "op",
            cmd.model_copy(update={"preview": altered, "confirmation": altered.digest}),
            a,
            d,
            T + 100,
            T,
            1000,
        )
    s = _exception(s)
    authorized = admit(b, s)[0]
    args = (c, w, a, authorized, s.requests[d.intent], b.intents[0], s.routes[0])
    with pytest.raises(Conflict, match="consent"):
        life.check_entry(*args, T + 100, claim=True)
    assert life.check_entry(*args, T, claim=True).grant.used_intent == d.intent
    assert life.check_entry(*args, T).grant.used_intent == d.intent
    with pytest.raises(Conflict, match="consent"):
        life.check_entry(*args, T, claim=True)
    out = life.settle(c, w, "S1", _cycle(a), T + 1)
    assert out.stage == "verified" and out.credited == 1
    with pytest.raises(Conflict, match="graduation"):
        life.graduate(c, w, "S1", a, T + 1)
    switch(c, w, b, proposal(w, b, s, access, automatic_graduation=True), T + 1)
    control(c, w, b, "resume", T + 2)
    with pytest.raises(Conflict, match="graduation"):
        life.graduate(
            c, w, "S1", a.model_copy(update={"graduation_allowed": False}), T + 2
        )
    assert life.graduate(c, w, "S1", a, T + 2).stage == "normal"


@pytest.mark.parametrize(
    "kw,reason",
    [
        ({"arrival_known": False}, "telemetry_missing"),
        ({"protected": False}, "protection_failed"),
        ({"forced": True}, "emergency_adjustment"),
        ({"bounded": False}, "execution_divergence"),
        ({"adverse_usd": 0}, "cycle_risk_missing"),
        ({"intended_exit": False}, "execution_divergence"),
        ({"cost_usd": None}, "telemetry_missing"),
        ({"reconciled": False}, "execution_divergence"),
    ],
)
def test_missing_proof_never_earns_credit(kw: dict, reason: str) -> None:
    c, w, a = _start()
    cycle = _cycle(a, **kw)
    out = life.settle(c, w, "S1", cycle, T + 1)
    assert out.credited == 0 and reason in out.holds
    assert out == life.settle(c, w, "S1", cycle, T + 2)
    if kw.get("forced"):
        assert out.total_usd == 0
    with pytest.raises(Conflict):
        life.graduate(c, w, "S1", a, T + 2)


def test_no_fill_loss_and_correction_across_tiers() -> None:
    c, w, a = _start(cycles=2)
    out = life.settle(c, w, "S1", _cycle(a, 1, units=0), T + 1)
    assert out.credited == 0 and not out.holds and out.total_usd == 0
    out = life.settle(c, w, "S1", _cycle(a, 2), T + 2)
    assert out.credited == 1 and out.stage == "trial"
    out = life.settle(c, w, "S1", _cycle(a, 3), T + 3)
    assert out.credited == 2 and out.stage == "verified"
    assert life.graduate(c, w, "S1", a, T + 4).total_r == -1
    out = life.correct_cash(c, w, "S1", "c3", "funding-1", D(-4), T + 5)
    assert out.total_r == -5 and "loss_five_r" in out.holds
    assert out == life.correct_cash(c, w, "S1", "c3", "funding-1", D(-4), T + 6)
    with pytest.raises(Conflict):
        life.correct_cash(c, w, "S1", "c3", "funding-1", D(-8), T + 6)


def test_peak_to_trough_dollar_and_consecutive_cost_limits() -> None:
    c, w, a = _start(baseline=D(100))
    life.settle(c, w, "S1", _cycle(a, 1, "8"), T + 1)
    out = life.settle(c, w, "S1", _cycle(a, 2, "-10"), T + 2)
    assert out.total_r == -2 and out.peak_r == 8 and out.holds == ("drawdown_ten_r",)
    c, w, a = _start(baseline=D(100))
    out = life.settle(c, w, "S1", _cycle(a, 1, "-50", adverse_usd=30), T + 1)
    assert out.holds == ("strategy_dollar_limit",)
    c, w, a = _start(cycles=5)
    for n in (1, 2, 3):
        out = life.settle(c, w, "S1", _cycle(a, n, cost_usd=".21"), T + n)
    assert out.cost_overruns == 3 and out.holds == ("three_cost_overruns",)
