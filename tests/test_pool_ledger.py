"""Reconcile a second signed-cash calculation at every event, including zero net."""

import sqlite3
from decimal import Decimal as D

import pytest

from forven.portfolio.ledger import Conflict
from forven.portfolio.ownership import Account, Writer, authorize, provision
from forven.portfolio.pool_health import DAY, Equity, Mark, Page, history, mark
from forven.portfolio.pool_ledger import (
    LegSpec,
    Part,
    Posting,
    apportion,
    funding,
    inspect,
    legs,
    post,
    rebuild,
    signed,
)
from forven.portfolio.schema import install


def wallet() -> tuple[sqlite3.Connection, Writer]:
    conn = sqlite3.connect(":memory:")
    install(conn)
    conn.execute("BEGIN IMMEDIATE")
    return conn, provision(
        conn, Account(network="simulation", owner="test"), "v", 0, 10_000
    )


def fill(key: str, n: int, delta: str, price: int, entry: bool = True) -> Posting:
    start = (
        LegSpec(
            key=key,
            strategy=key,
            binding="v",
            asset="BTC",
            side="long" if D(delta) > 0 else "short",
            stop=95000 if D(delta) > 0 else 105000,
            family="f",
            cluster="x",
            stage="trial",
            tier=".5",
            cost_per_unit=5,
        )
        if entry
        else None
    )
    return Posting(
        event_id=f"f{n}",
        occurred_ms=n,
        kind="fill",
        asset="BTC",
        parent=f"o{n}",
        price=price,
        parts=(Part(leg=key, delta=delta, fee=".10", start=start),),
        venue_units=delta,
        venue_cash="-.1",
    )


def test_four_fills_exact_net_and_costs() -> None:
    c, w = wallet()
    for item, expected, px in [
        (fill("A", 1, ".001", 100000), ".001", 100000),
        (fill("B", 3, "-.001", 100000), "0", 100000),
        (fill("B", 5, ".001", 90000, False), ".001", 90000),
        (fill("A", 6, "-.001", 110000, False), "0", 110000),
    ]:
        n = item.occurred_ms
        assert post(c, w, item, n)
        assert not post(c, w, item, n)
        assert inspect(c, w.account, {"BTC": D(px)})["matched"]
        assert signed(legs(c, w.account), "BTC") == D(expected)
        assert legs(c, w.account, closed=True) == rebuild(c, w.account)
        if n == 1:
            assert funding(c, w, "BTC", "u1", 2, 2, D(100000), D(".001"), D("-.1"))
        if n == 3:
            assert funding(c, w, "BTC", "u2", 4, 4, D(100000), D(".001"), D("0"))
            assert len(legs(c, w.account)) == 2
        if n == 5:
            assert legs(c, w.account)["A"].signed * 90000 == 90
            assert inspect(c, w.account, {"BTC": D(px)})["gross"] == 0
    check = inspect(c, w.account, {})
    assert check["matched"] and check["net"] == D("19.50") and check["gross"] == 20
    rebate = Posting(
        event_id="r",
        occurred_ms=7,
        kind="fee",
        asset="BTC",
        parent="f6",
        parts=(Part(leg="A", fee="-.01"),),
        venue_units=0,
        venue_cash=".01",
    )
    assert post(c, w, rebate, 7)
    assert inspect(c, w.account, {})["net"] == D("19.51")
    assert not post(c, w, rebate.model_copy(update={"parent": "different"}), 8)
    assert authorize(c, w, 9)["incident"] == "conflicting_posting"


def test_reverse_exit_staggered_legs_and_withheld_funding() -> None:
    c, w = wallet()
    for p in [
        fill("A", 1, ".001", 100000),
        fill("B", 2, "-.002", 50000),
        fill("A", 3, "-.001", 60000, False),
        fill("B", 4, ".002", 70000, False),
    ]:
        assert post(c, w, p, p.occurred_ms)
        assert inspect(c, w.account, {"BTC": D(60000)})["matched"]
        if p.occurred_ms == 2:
            assert signed(legs(c, w.account), "BTC") == D("-.001")
    assert inspect(c, w.account, {})["gross"] == -80
    assert not funding(c, w, "BTC", "absent", 2, 5, D(50000), D(".01"), None)
    assert authorize(c, w, 5)["incident"] == "funding_unresolved"


def test_fee_split_largest_remainder_and_rollback() -> None:
    for sign in (1, -1):
        amounts = apportion(
            D(".05") * sign, {"B": D(10), "A": D(10), "C": D(10)}, D(".01")
        )
        assert amounts == {
            "A": D(".02") * sign,
            "B": D(".02") * sign,
            "C": D(".01") * sign,
        }
    c, w = wallet()
    c.execute("SAVEPOINT torn")
    post(c, w, fill("A", 1, ".001", 100000), 1)
    c.execute("ROLLBACK TO torn")
    assert not legs(c, w.account) and not rebuild(c, w.account)


def test_flows_preserve_loss_across_midnight() -> None:
    e = Equity.open(DAY - 10, D(1000)).step(DAY - 1, D(980), D(980))
    assert e.nav == D(".98") and e.equity == 1960 and e.peak == 1
    assert e.floors(D(".03"), D(".05")) == (1940, 1900)
    with pytest.raises(Conflict):
        e.step(DAY, D(1960))
    e = e.step(DAY, D(1960), D(-980), day_open=D(1960))
    assert (
        e.equity == 980
        and e.pnl_usd == -20
        and e.floors(D(".03"), D(".05")) == (D("950.60"), 950)
    )
    e = e.step(DAY + 1, D(1050))
    assert e.peak == D("1.05") and e.day == D(".98")


def test_suspense_and_paged_recovery() -> None:
    c, w = wallet()
    item = Mark(
        identifier="opening",
        at_ms=1,
        previous=None,
        sequence=0,
        equity=1000,
        flow=0,
        prices={},
        history_complete=True,
        account=w.account,
        cause="baseline",
        precision=".01",
    )
    assert mark(c, w, item, 1, journal_net=D(0), positions_match=True).nav == 1
    top = item.model_copy(
        update={
            "identifier": "dep",
            "at_ms": 2,
            "previous": "opening",
            "sequence": 1,
            "equity": D(1100),
            "flow": D(100),
            "cause": "deposit",
        }
    )
    assert mark(c, w, top, 2, journal_net=D(0), positions_match=True).nav == 1
    bad = top.model_copy(
        update={"identifier": "gap", "previous": "dep", "sequence": 2, "at_ms": 3}
    )
    assert mark(c, w, bad, 3, journal_net=D(0), positions_match=True) is None
    assert authorize(c, w, 3)["incident"] == "unexplained_cash"
    first = Page(
        scope="s",
        first=2,
        fingerprints=("a", "b"),
        complete=False,
        truncated=False,
        next_cursor="more",
    )
    last = Page(
        scope="s",
        first=3,
        fingerprints=("b", "c"),
        complete=True,
        truncated=False,
        next_cursor=None,
    )
    assert history("s", (first, last), 2, 4) == ("a", "b", "c")
    for change in [
        {"first": 4},
        {"truncated": True},
        {"fingerprints": ("bad", "c")},
        {"complete": False},
    ]:
        with pytest.raises(Conflict):
            history("s", (first, last.model_copy(update=change)), 2, 4)
