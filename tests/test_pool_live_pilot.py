"""Run actual isolated signing, order, protection and ledger paths with an in-process exchange."""

from __future__ import annotations

from decimal import Decimal

import pytest
from hyperliquid.utils import signing

from forven.exchange.pool_live import controls, custody, journal, signals
from forven.exchange.pool_live.coordinator import Coordinator
from forven.exchange.pool_live.gateway import Gateway
from forven.portfolio import (
    ownership,
    pool_ledger as ledger,
    pool_lifecycle as life,
    pool_protection as stops,
)
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity
from tests.pool_pilot import Pilot


@pytest.fixture
def pilot(monkeypatch: pytest.MonkeyPatch) -> Pilot:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    return Pilot()


def test_short_handoff_and_stale_signed_command_do_not_arm(pilot: Pilot) -> None:
    l = pilot
    s = l.session
    assert signals.enroll(s, l.paper()).qualified
    with pytest.raises(Conflict, match="already_enrolled"):
        signals.enroll(s, l.paper())
    first = l.runner.once()
    controls.checkpoint(s, first.cut)
    l.tick(59000)
    second = l.runner.once()
    with pytest.raises(Conflict, match="quiescent"):
        controls.execute(s, l.command("arm"), second.cut)
    with pytest.raises(Conflict, match="state_changed"):
        controls.execute(s, l.command("resume", prior_revision=77), second.cut)
    assert not l.v.posts


@pytest.mark.parametrize(
    "bad",
    [
        "execution_verified",
        "deflated_sharpe",
        "held_back",
        "paper_confirmation",
        "live_admission",
        "robustness",
        "execution_owner",
    ],
)
def test_every_incumbent_condition_is_checked_again(pilot: Pilot, bad: str) -> None:
    l = pilot
    envelope = l.paper()
    data = envelope.paper
    b = data.review.basis
    b = b.model_copy(update={"checks": {**b.checks, bad: "fail"}})
    data = data.model_copy(
        update={"review": data.review.model_copy(update={"basis": b})}
    )
    with pytest.raises(Conflict, match="promotion_evidence"):
        signals.enroll(
            l.session, signals.Enrollment(paper=data, seal=l.seal("gate", data.key))
        )
    assert not l.c.execute("SELECT 1 FROM pool_lifecycle").fetchone()


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("partial", [None, Decimal(".00013")])
def test_actual_signed_entry_stop_and_immediate_exit(
    pilot: Pilot, lost: bool, partial: Decimal | None
) -> None:
    l, v, r = pilot, pilot.v, pilot.runner
    l.resume()
    scope = l.session.p.account
    v.lose_reply = lost
    v.partial = partial
    signal = l.scan()
    first = r.once(signal)
    assert first.outcome.state == ("unknown" if lost else "observed_response")
    assert first.frame.decisions[0].status == "accepted"
    assert not ledger.legs(l.c, scope)  # no synthetic fill on an ack
    assert v.net == (partial or Decimal(".00015"))
    assert len(v.posts) == 1 and ownership.pending(l.c, scope)
    envelope = v.posts[0]
    order = envelope["action"]["orders"][0]
    assert (
        order["b"]
        and not order["r"]
        and order["s"] == "0.00015"
        and order["p"] == "100500"
    )
    assert len(order["c"]) == 34 and order["c"].startswith("0x")
    assert envelope["signature"] == signing.sign_l1_action(
        l.account,
        envelope["action"],
        None,
        envelope["nonce"],
        envelope["expiresAfter"],
        False,
    )
    l.tick()
    repair = r.once(urgent=True)
    assert repair.repairs == ("BTC",) and repair.outcome
    assert not stops.verified(l.c, scope, "BTC")
    protection = v.posts[1]["action"]["orders"][0]
    assert protection["r"] and not protection["b"] and Decimal(protection["s"]) == v.net
    assert protection["t"] == {
        "trigger": {"isMarket": True, "triggerPx": "94525", "tpsl": "sl"}
    }
    assert ledger.signed(ledger.legs(l.c, scope), "BTC") == v.net
    assert l.c.execute("SELECT state FROM pool_orders").fetchone()[0] == (
        "cancelled" if partial else "filled"
    )
    l.tick()
    assert not r.once(urgent=True).outcome
    assert stops.verified(l.c, scope, "BTC", now=l.now)
    assert not ownership.pending(l.c, scope)
    v.partial = None
    l.tick()
    assert r.once(l.scan(close=True), urgent=True).outcome and not v.net
    assert v.posts[-1]["action"]["orders"][0]["r"]
    l.tick()
    assert r.once(urgent=True).outcome
    assert v.posts[-1]["action"] == {"type": "cancel", "cancels": [{"a": 0, "o": 102}]}
    l.tick()
    assert not r.once(urgent=True).outcome and ownership.clean(l.c, scope)
    assert l.c.execute("SELECT count(*) FROM pool_cycles").fetchone() == (1,)
    assert len(v.posts) == 4
    assert len(set(o["nonce"] for o in v.posts)) == 4
    assert ledger.inspect(l.c, scope, {"BTC": v.mark})["net"] == Decimal("-0.002")
    assert not journal.owned(l.c) and v.budget.room() > 140
    assert life.get(l.c, scope, "example").stage == "verified"
    assert (
        l.c.execute("SELECT count(*) FROM hl_facts WHERE kind='Trade'").fetchone()[0]
        == 2
    )
    assert l.account.key.hex() not in "\n".join(l.c.iterdump())


def test_no_retry_for_unknown_even_after_process_death(pilot: Pilot) -> None:
    l, v = pilot, pilot.v
    l.resume()
    v.lose_reply = True
    assert l.runner.once(l.scan()).outcome.state == "unknown"
    v.lose_reply = False
    l.tick(1)
    previous = l.session
    l.session = l.boot()
    l.v.now += custody.LEASE_MS + custody.SKEW
    l.start()
    s = l.session
    assert controls.state(l.c, s.p.account)["prior_state"] == "paused"
    r = Coordinator(s, v.collector, Gateway(s, v.collector, l.account))
    assert r.once(urgent=True).outcome
    assert len(v.posts) == 2 and v.posts[-1]["action"]["orders"][0]["r"]
    l.tick()
    r.once(urgent=True)
    assert (
        controls.state(l.c, s.p.account)["prior_state"] == "reduce_only"
    )  # 10 second stop deadline was missed
    assert not ownership.pending(l.c, s.p.account)
    assert len(ledger.legs(l.c, s.p.account)) == 1 and previous.id != s.id
    assert [x[0] for x in l.c.execute("SELECT state FROM pool_orders")] == ["filled"]


def test_mispriced_or_manually_changed_stop_never_counts(pilot: Pilot) -> None:
    l, v = pilot, pilot.v
    l.resume()
    l.runner.once(l.scan())
    l.tick()
    l.runner.once(urgent=True)
    v.orders[102]["order"]["triggerPx"] = "94524"
    l.tick()
    with pytest.raises(Conflict, match="stop_readback"):
        l.runner.once(urgent=True)
    assert not stops.verified(l.c, l.session.p.account, "BTC") and len(v.posts) == 2


@pytest.mark.parametrize(
    "issue", ["paused", "price", "spend", "mark", "controls", "time", "power"]
)
def test_last_boundary_rejects_drift_and_frees_only_unsent(
    pilot: Pilot, issue: str
) -> None:
    l, v, s = pilot, pilot.v, pilot.session
    l.resume()
    r = l.runner
    source = l.scan()
    frame = r.evaluate(r.inspect(), source)
    job = r.next_job(frame)
    assert job
    if issue == "paused":
        controls.execute(s, l.command("pause"), frame.cut)
    elif issue == "price":
        v.changes["l2Book"] = lambda a: {
            **a,
            "levels": [a["levels"][0], [{"px": "100501", "sz": "10"}]],
        }
    elif issue == "spend":
        v.equity -= 1
    elif issue == "mark":
        v.move(Decimal(100001))
    elif issue == "controls":
        l.tick(2)
        l.pulse_change = {"generation": identity("changed-policy")}
    elif issue == "power":
        l.local = "halted"
    else:
        l.tick(1100)
    with pytest.raises(Conflict):
        r.act(job)
    assert not v.posts and not ownership.pending(l.c, s.p.account)
    assert l.c.execute("SELECT sent_ms FROM pool_orders").fetchone() == (None,)
    assert journal.head(l.anchor).sequence == 0


def test_reserve_refuses_new_risk_if_immediate_recovery_would_be_starved(
    pilot: Pilot,
) -> None:
    l = pilot
    l.resume()
    l.v.budget.take(275)
    with pytest.raises(Conflict, match="protection_request_reserve"):
        l.runner.once(l.scan())
    assert not l.v.posts and l.v.budget.room() > 600


def test_no_retry_of_a_declined_bar(pilot: Pilot) -> None:
    l = pilot
    l.resume()
    source = l.scan(blocked="evidence_expired")
    assert not l.runner.once(source).outcome
    l.tick()
    second = l.runner.once(source)
    assert (
        not second.outcome
        and second.frame.batch.members[0].reason == "signal_already_reviewed"
    )
    assert not l.v.posts


def test_exact_signed_operator_confirmation_is_idempotent(pilot: Pilot) -> None:
    l = pilot
    l.resume()
    step = l.runner.once()
    command = l.command("pause")
    first = controls.execute(l.session, command, step.cut)
    assert first == controls.execute(l.session, command, step.cut)
    forged = command.model_copy(
        update={
            "instruction": command.instruction.model_copy(update={"action": "resume"})
        }
    )
    with pytest.raises(Conflict, match="signature_invalid"):
        controls.execute(l.session, forged, step.cut)
    assert controls.state(l.c, l.session.p.account)["prior_state"] == "paused"


@pytest.mark.parametrize("service", [False, True])
def test_veto_after_signing_burns_nonce_without_unknown_transport(
    pilot: Pilot, monkeypatch: pytest.MonkeyPatch, service: bool
) -> None:
    from forven.exchange.pool_live import gateway

    l = pilot
    l.resume()
    if service:
        l.runner.once(l.scan())
        l.tick()
    original = gateway.sign_l1_action

    def sign(*args: object) -> dict:
        signed = original(*args)
        l.local = "halted"
        return signed

    monkeypatch.setattr(gateway, "sign_l1_action", sign)
    result = l.runner.once(urgent=True) if service else l.runner.once(l.scan())
    assert result.outcome.state == "withheld" and len(l.v.posts) == int(service)
    assert journal.head(l.anchor).sequence == 1 + int(service)
    assert not ownership.pending(l.c, l.session.p.account)
    assert not journal.owned(l.c)
    assert controls.state(l.c, l.session.p.account)["incident"] == "signature_withheld"
    if service:
        assert l.v.net and not stops.verified(l.c, l.session.p.account, "BTC")
    else:
        assert l.c.execute("SELECT state,terminal_ms FROM pool_orders").fetchone() == (
            "withheld",
            l.now,
        )


def test_no_local_release_after_transport_is_entered(pilot: Pilot) -> None:
    l = pilot
    l.resume()
    l.v.fail = True
    assert l.runner.once(l.scan()).outcome.state == "unknown"
    l.tick()
    l.runner.once(urgent=True)
    assert len(l.v.posts) == 1 and journal.owned(l.c)
    assert ownership.pending(l.c, l.session.p.account) and not l.v.net


@pytest.mark.parametrize("source", ["deposit", "missing", "separate"])
def test_unvalued_cash_preserves_fills_stops_and_reductions(
    pilot: Pilot, source: str
) -> None:
    l, v, r = pilot, pilot.v, pilot.runner
    l.resume()
    scope = l.session.p.account
    first = r.once(l.scan())
    assert first.outcome
    l.tick()

    def change_cash() -> None:
        v.equity += 1
        if source != "missing":
            v.flows.append(
                {
                    "time": l.now - 10,
                    "hash": "0xcash1",
                    "delta": {"type": "deposit", "usdc": "1"},
                }
            )

    if source != "separate":
        change_cash()
    assert r.once(urgent=True).outcome
    assert v.posts[-1]["action"]["orders"][0]["r"]
    assert ledger.signed(ledger.legs(l.c, scope), "BTC") == v.net
    l.tick()
    if source == "separate":
        change_cash()
    observed = r.once(urgent=True)
    assert stops.verified(l.c, scope, "BTC", now=l.now)
    assert observed.frame and "wallet_unverified" in observed.frame.holds
    assert not observed.frame.boundary.runtime and not observed.frame.decisions
    assert controls.state(l.c, scope)["prior_state"] == "reduce_only"
    assert journal.quarantined(l.c) == (source != "missing")
    l.tick()
    closed = r.once(l.scan(close=True), urgent=True)
    assert closed.outcome and not v.net
    assert v.posts[-1]["action"]["orders"][0]["r"]
    l.tick()
    r.once(urgent=True)
    l.tick()
    r.once(urgent=True)
    assert not l.c.execute("SELECT 1 FROM pool_cycles").fetchone()
    assert not ledger.legs(l.c, scope)
    assert len(v.posts) == 4
    assert not journal.owned(l.c)
    assert l.c.execute(
        "SELECT COUNT(*) FROM hl_facts WHERE kind='Trade'"
    ).fetchone() == (2,)
    assert controls.state(l.c, scope)["incident"]


def test_signal_revision_during_readback_preserves_fill_and_stop(pilot: Pilot) -> None:
    l, r = pilot, pilot.runner
    l.resume()
    v = l.v
    first = l.scan()
    prior = first.scan.reports[0]
    assert r.once(first).outcome
    assert v.net > 0 and not ledger.legs(l.c, l.session.p.account)
    l.tick()
    revised = l.scan(
        bar_ms=prior.bar_ms, cutoff_ms=prior.cutoff_ms, reference=prior.reference + 1
    )
    repair = r.once(revised, urgent=True)
    assert repair.repairs and repair.outcome
    assert (
        len(v.posts) == 2
        and v.posts[-1]["action"]["orders"][0]["t"]["trigger"]["tpsl"] == "sl"
    )
    assert ledger.signed(ledger.legs(l.c, l.session.p.account), "BTC") == v.net
    assert l.c.execute("SELECT state,incident FROM pool_owners").fetchone() == (
        "reduce_only",
        "scanner_receipt_invalid",
    )
    assert l.c.execute("SELECT count(*) FROM hl_decisions").fetchone() == (1,)
    l.tick()
    r.once(urgent=True)
    assert stops.verified(l.c, l.session.p.account, "BTC")


@pytest.mark.parametrize("lots", [1, 9, 10, 11])
def test_under_minimum_close_requires_exact_signed_lot_and_only_goes_flat(
    monkeypatch: pytest.MonkeyPatch, lots: int
) -> None:
    from tests.pool_pilot import MockExchange
    from tests.test_pool_live_stream import hello, price, stream

    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    monkeypatch.setattr(MockExchange, "residual_lots", (1, 10))
    l = Pilot()
    l.resume()
    v = l.v
    v.partial = Decimal(lots).scaleb(-5)
    st = stream.Stream(l.target, ("BTC",), 1000, v.clock)
    l.runner.once(l.scan())
    hello(l, st)
    assert st.reconciled(st.status(l.now)["revision"], l.now)
    l.tick(50)
    price(st, "94999")
    price(st)
    st.drain(l.session)
    units = v.partial
    v.partial = None
    l.tick()
    l.runner.once(urgent=True)
    assert Decimal(v.posts[-1]["action"]["orders"][0]["s"]) == units
    l.tick()
    l.runner.once(urgent=True)
    assert stops.verified(l.c, l.session.p.account, "BTC") or not v.net
    if lots == 9:
        assert v.net == units and len(v.posts) == 2
        assert l.c.execute("SELECT reason FROM pool_exits").fetchall() == [
            ("minimum_exit",)
        ]
        return
    assert not v.net
    ioc = v.posts[-1]["action"]["orders"][0]
    assert ioc["r"] and not ioc["b"] and Decimal(ioc["s"]) == units
    assert ioc["t"] == {"limit": {"tif": "Ioc"}}
    l.tick()
    l.runner.once(urgent=True)
    assert not ledger.legs(l.c, l.session.p.account)
    assert not l.c.execute("SELECT 1 FROM pool_exits").fetchone()


def test_lot_recovery_requires_all_four_per_size_receipts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.pool_pilot import MockExchange

    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    monkeypatch.setattr(MockExchange, "residual_lots", (10,))
    l = Pilot()
    p = l.approved.packet
    cert = p.certification
    cert.check(l.m, p.evidence, l.now)
    for k in (
        "residual_stop_buy_10",
        "residual_stop_sell_10",
        "residual_ioc_buy_10",
        "residual_ioc_sell_10",
    ):
        r = cert.routes["BTC"].copy()
        r.pop(k)
        with pytest.raises(Conflict, match="venue_certification_missing"):
            cert.model_copy(update={"routes": {"BTC": r}}).check(l.m, p.evidence, l.now)


@pytest.mark.parametrize(
    "phase", ["first_fill", "resting", "lost_reply", "partial", "small", "halted"]
)
def test_gap_through_an_unplaceable_emergency_trigger(pilot: Pilot, phase: str) -> None:
    l, v, r = pilot, pilot.v, pilot.runner
    scope = l.session.p.account
    l.resume()
    if phase == "small":
        v.partial = Decimal(".00009")
    r.once(l.scan())
    v.partial = None
    if phase in ("resting", "halted"):
        for _ in range(2):
            l.tick()
            r.once(urgent=True)
        assert stops.verified(l.c, scope, "BTC")
        if phase == "halted":
            controls.execute(l.session, l.command("halt"), None)
    if phase == "lost_reply":
        v.lose_reply = True
    if phase == "partial":
        v.partial = Decimal(".00003")
    prior = len(v.posts)
    original = v.net
    v.move(Decimal(94000))
    l.tick()
    y = r.once(urgent=True)
    assert y.repairs == ("BTC",)
    assert not stops.verified(l.c, scope, "BTC")
    assert controls.state(l.c, scope)["prior_state"] != "running"
    if phase in ("small", "halted"):
        assert not y.outcome and len(v.posts) == prior and v.net == original
        assert l.c.execute("SELECT 1 FROM pool_exits").fetchone()
        return
    assert len(v.posts) == prior + 1
    order = v.posts[-1]["action"]["orders"][0]
    assert order["r"] and not order["b"] and Decimal(order["s"]) == original
    assert order["t"] == {"limit": {"tif": "Ioc"}}
    if phase == "lost_reply":
        assert y.outcome.state == "unknown"
    v.partial = None
    v.lose_reply = False
    for _ in range(2):
        l.tick()
        r.once(urgent=True)
    assert not v.net and not ledger.legs(l.c, scope)
    assert not l.c.execute("SELECT 1 FROM pool_exits").fetchone()
    assert controls.state(l.c, scope)["prior_state"] == "reduce_only"
    if phase == "lost_reply":
        assert len(v.posts) == prior + 1
    if phase == "partial":
        assert len(v.posts) == prior + 2
        assert Decimal(v.posts[-1]["action"]["orders"][0]["s"]) == original - Decimal(
            ".00003"
        )
