"""Integrated synthetic drill, including price moves between offset exits."""

from contextlib import closing
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient

from forven.live_pool import admit
from forven.portfolio import ownership, pool_drill
from forven.portfolio import pool_engine as engine
from forven.portfolio import pool_ledger as ledger
from forven.portfolio import pool_orders as orders
from forven.portfolio import pool_protection as guard
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from tests.test_portfolio_api import client as client


@pytest.mark.parametrize("long_first", [False, True])
def test_exact_order_settlement_with_paused_offset_exit(long_first: bool) -> None:
    report = pool_drill.run(long_first=long_first)
    assert report["clean"] and report["disarmed"] and report["settled_cycles"] == 2
    assert report["order_count"] == 4 and report["protection_count"] == 2
    assert report["net_pnl"] == "19.5" and report["fees"] == "0.4"
    one, flat, reopen, done = report["steps"]
    assert one["net"] == "0.001" and one["stop"] == "84575"
    assert (
        flat["net"] == "0"
        and flat["watched"] == 2
        and flat["long"] == flat["short"] == "0.001"
    )
    assert not flat["stop"] and D(flat["margin"]) >= 100 and D(flat["stress"]) > 0
    assert (
        reopen["posture"] == "paused"
        and not reopen["reduce_only"]
        and reopen["watched"] == 1
    )
    assert reopen["net"] == ("-0.001" if long_first else "0.001")
    assert reopen["notional"] == ("-110" if long_first else "90")
    assert reopen["stop"] == ("115575" if long_first else "84575")
    assert done["gross"] == "20" and done["net"] == "0" and done["net_pnl"] == "19.5"
    assert (
        done["equity"] == "10019.5"
        and done["funding"] == "-0.1"
        and done["watched"] == 0
    )
    assert all(step["matched"] and step["size"] == "0.001" for step in report["steps"])


def test_four_hundred_normal_fails_despite_same_hundred_dollar_trial() -> None:
    b, s = pool_drill._inputs()
    requests = {
        key: t.model_copy(
            update={
                "contract": t.contract.model_copy(update={"fixed_size": D(400)}),
                "tiers": (D(".25"), D(".5"), D(".75")),
            }
        )
        for key, t in s.requests.items()
    }
    d = next(
        x
        for x in admit(b, s.model_copy(update={"requests": requests}))
        if x.strategy == "A"
    )
    assert (
        d.fit.status == "neither"
        and d.fit.trials[0].notional == 100
        and not d.fit.trials[0].blockers
    )
    assert d.fit.normal.stress == D("103.21") and "pool_stress" in d.reasons


def test_rehearsal_disconnect_blocks_increases_and_recovers_unsent_trigger() -> None:
    with closing(pool_drill._Rehearsal()) as d:
        d.enroll()
        d.switch()
        d.execute("A", D(100000), T, close=False)
        d.px = D(110000)
        triggered = d.frame(T + 20)
        assert triggered.due[0].reason == "target" and not triggered.decisions
        d.px = D(100000)
        after = d.frame(T + 25, candidate="B", buy=False)
        assert (
            after.due[0].reason == "residual"
            and after.due[0].due == triggered.due[0].due
        )
        with pytest.raises(Conflict, match="held"):
            engine.reserve(d.c, d.w, after, T + 25)
        assert len(d.venue.posts) == 1
        d.net = D("0")
        with pytest.raises(Conflict, match="reconciliation"):
            d.frame(T + 30)
        assert ownership.authorize(d.c, d.w, T + 30)["state"] == "reduce_only"
        assert ledger.signed(ledger.legs(d.c, d.scope), "BTC") == D(".001")
        assert guard.current(d.c, d.scope, "BTC").stop


def test_api_is_deterministic_and_does_not_touch_the_application_book(
    client: TestClient,
) -> None:
    from forven.db import get_db

    def counts() -> dict[str, int]:
        with get_db() as c:
            return {
                k: c.execute(f"SELECT COUNT(*) FROM {k}").fetchone()[0]
                for k in (
                    "pool_orders",
                    "pool_mandates",
                    "pool_commands",
                    "pool_marks",
                    "pool_legs",
                    "pool_postings",
                )
            }

    before = counts()
    data = client.get("/api/portfolio/pool/drill").json()
    assert (
        data["synthetic"]
        and not data["activation_allowed"]
        and data == pool_drill.run()
    )
    assert (
        client.get("/api/portfolio/pool/drill?long_first=true").json()["exit_first"]
        == "A"
    )
    assert client.get("/api/portfolio/pool/drill?long_first=unknown").status_code == 422
    assert counts() == before


def test_scheduled_exit_checked_at_dispatch_as_well_as_reservation() -> None:
    with closing(pool_drill._Rehearsal()) as d:
        d.enroll()
        d.switch()
        d.execute("A", D(100000), T, close=False)
        leg = next(iter(ledger.legs(d.c, d.scope).values()))
        end = leg.opened_ms + leg.spec.rules.max_holding_ms
        assert orders.guard_exit_due(leg, d.b, end - 1) is None
        assert orders.guard_exit_due(leg, d.b, end) == "time"


def _close_signal(d: pool_drill._Rehearsal) -> engine.CloseSignal:
    leg = next(iter(ledger.legs(d.c, d.scope).values()))
    return engine.CloseSignal(
        account=d.scope,
        leg=leg.spec.key,
        binding=leg.spec.binding,
        strategy=leg.spec.strategy,
        asset=leg.spec.asset,
        bar_ms=T + 15,
        known_ms=T + 18,
    )


def test_independent_strategy_exit_fences_a_reserved_entry_and_survives_restart() -> (
    None
):
    import sqlite3

    with closing(pool_drill._Rehearsal()) as d:
        d.enroll()
        d.switch()
        d.execute("A", D(100000), T, close=False)
        opening = d.frame(T + 14, candidate="B", buy=False)
        reserved = engine.reserve(d.c, d.w, opening, T + 14)
        assert reserved.wires
        signal = _close_signal(d)
        request = d.frame(T + 20, candidate="B", buy=False, closes=(signal, signal))
        assert "exit_due" in request.holds and not request.decisions
        assert request.due[0].reason == "signal" and request.due[0].due.due_ms == T + 18
        assert request.boundary.generation > reserved.generation
        with pytest.raises(Conflict):
            orders.begin_send(
                d.c,
                d.w,
                reserved,
                request.boundary,
                T + 20,
                batch=opening.batch,
                settings=opening.settings,
            )
        assert len(d.venue.posts) == 1
        d.c.commit()
        with closing(sqlite3.connect(":memory:")) as restarted:
            d.c.backup(restarted)
            assert (
                restarted.execute(
                    "SELECT count(*) FROM portfolio_events WHERE kind='strategy_exit'"
                ).fetchone()[0]
                == 1
            )
            due = engine.obligations(restarted, d.scope, request.batch, T + 25)
            assert len(due) == 1 and due[0].due == request.due[0].due
        d.begin()
        retry = d.frame(T + 25, closes=(signal,))
        assert retry.due[0].due == request.due[0].due
        assert retry.due[0].reason == "residual"


@pytest.mark.parametrize(
    "change",
    [
        {"account": "unknown"},
        {"binding": "another"},
        {"strategy": "B"},
        {"asset": "ETH"},
        {"leg": "other"},
        {"bar_ms": T - 1000},
        {"known_ms": T + 30},
    ],
)
def test_an_exit_for_the_wrong_position_is_an_incident(
    change: dict[str, str | int],
) -> None:
    with closing(pool_drill._Rehearsal()) as d:
        d.enroll()
        d.switch()
        d.execute("A", D(100000), T, close=False)
        signal = _close_signal(d).model_copy(update=change)
        frame = d.frame(T + 20, candidate="B", buy=False, closes=(signal,))
        assert (
            not frame.due
            and not frame.decisions
            and "exit_binding_unknown" in frame.holds
        )
        assert ownership.authorize(d.c, d.w, T + 20)["state"] == "reduce_only"
        assert len(d.venue.posts) == 1


def test_full_stop_takes_priority_over_an_unfilled_scale_out() -> None:
    with closing(pool_drill._Rehearsal()) as d:
        d.enroll()
        d.switch()
        d.execute("A", D(100000), T, close=False)
        signal = _close_signal(d)
        d.c.execute(
            "INSERT INTO pool_exits VALUES(?,?,?,?,?)",
            (d.scope, signal.leg, T + 10, "0.0001", "partial"),
        )
        d.px = D(84900)
        frame = d.frame(T + 20, closes=(signal,))
        assert frame.due[0].reason == "stop"
        assert frame.due[0].due.units == D(".001") and frame.due[0].due.due_ms == T + 10
        d.px = D(100000)
        assert d.frame(T + 25).due[0].due == frame.due[0].due
