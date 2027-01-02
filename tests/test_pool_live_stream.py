"""Public market events may require action but never authorize a trade or settle a fill."""

from __future__ import annotations
from decimal import Decimal
from typing import Any
import pytest
from forven.exchange.pool_live import stream
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import encode
from tests.pool_pilot import Pilot


@pytest.fixture
def market(monkeypatch: pytest.MonkeyPatch) -> tuple[Pilot, stream.Stream]:
    monkeypatch.setenv("FORVEN_ALLOCATION_MODE", "pool")
    lab = Pilot()
    return lab, stream.Stream(
        lab.target, ("BTC",), lab.m.max_mark_age_ms, lambda: lab.now
    )


def send(st: stream.Stream, ch: str, data: Any) -> None:
    st.received(encode({"channel": ch, "data": data}))


def price(st: stream.Stream, p: str = "100000") -> None:
    send(
        st,
        "activeAssetCtx",
        {"coin": "BTC", "ctx": {"markPx": p, "oraclePx": "100000"}},
    )


def hello(l: Pilot, st: stream.Stream) -> None:
    for m in st.messages:
        send(st, "subscriptionResponse", m)
    send(
        st,
        "webData3",
        {
            "userState": {
                "user": l.target.owner,
                "isVault": False,
                "serverTime": l.now,
                "cumLedger": "0.0",
                "agentAddress": None,
                "agentValidUntil": None,
            },
            "perpDexStates": [{"totalVaultEquity": "0.0"}],
        },
    )
    send(st, "userFills", {"user": l.target.owner, "isSnapshot": True, "fills": []})
    send(
        st,
        "l2Book",
        {
            "time": l.now,
            "coin": "BTC",
            "levels": [[{"px": "99999", "sz": "2"}], [{"px": "100001", "sz": "3"}]],
        },
    )
    assert not st.ready(l.now)
    price(st)
    assert st.ready(l.now)


def test_cut_after_subscription_and_no_gap_races(market: tuple) -> None:
    l, st = market
    hello(l, st)
    assert not st.permit(l.session)
    rev = st.status(l.now)["revision"]
    send(
        st,
        "userFills",
        {"isSnapshot": False, "user": l.target.owner, "fills": [{"oid": 999}]},
    )
    assert not st.reconciled(rev, l.now)
    assert st.reconciled(st.status(l.now)["revision"], l.now)
    assert st.permit(l.session)
    assert not l.c.execute("SELECT 1 FROM hl_facts").fetchone()
    send(st, "orderUpdates", [{"order": {"oid": 3}}])
    assert not st.permit(l.session)
    l.tick(1001)
    assert not st.ready(l.now) and st.status(l.now)["gaps"] == 1
    st.disconnect()
    hello(l, st)
    assert not st.permit(l.session)


@pytest.mark.parametrize(
    "case",
    [
        "foreign",
        "no_snap",
        "restart",
        "unknown",
        "duplicate",
        "overflow",
        "regression",
        "bad_mark",
        "bad_json",
    ],
)
def test_disconnect_on_invalid_messages(
    market: tuple, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    l, st = market
    if case != "no_snap":
        hello(l, st)
        st.reconciled(st.status(l.now)["revision"], l.now)
    with pytest.raises(Conflict):
        if case == "foreign":
            send(st, "userFundings", {"user": "someone-else"})
        elif case == "unknown":
            send(st, "arbitrary", {"coin": "BTC"})
        elif case == "restart":
            send(
                st,
                "userFills",
                {"user": l.target.owner, "isSnapshot": True, "fills": []},
            )
        elif case == "no_snap":
            send(st, "userFills", {"user": l.target.owner, "fills": []})
        elif case == "duplicate":
            send(st, "subscriptionResponse", st.messages[0])
        elif case == "overflow":
            monkeypatch.setattr(stream, "MAX_BUFFER", 1)
            price(st)
        elif case == "regression":
            l.v.now -= 10
            price(st)
        elif case == "bad_json":
            st.received(b'{"channel":"pong","channel":"userFills"}')
        else:
            price(st, "0")
    assert not st.permit(l.session)


@pytest.mark.parametrize("reconnect", [False, True])
def test_brief_crossing_is_durable_before_recovery(
    market: tuple, reconnect: bool
) -> None:
    l, st = market
    l.resume()
    l.runner.once(l.scan())
    for _ in range(2):
        l.tick()
        l.runner.once(urgent=True)
    assert l.v.net > 0
    hello(l, st)
    st.reconciled(st.status(l.now)["revision"], l.now)
    assert not st.drain(l.session)
    l.tick()
    price(st, "94999")
    price(st)
    assert not st.permit(l.session)
    if reconnect:
        st.disconnect()
        hello(l, st)
    assert st.drain(l.session)
    assert not st.drain(l.session)
    assert l.c.execute("SELECT reason FROM pool_exits").fetchall() == [("trigger",)]
    l.tick()
    step = l.runner.once(urgent=True)
    assert step.outcome and l.v.net == Decimal(0)


def test_websocket_is_bound_to_fixed_read_only_host(
    market: tuple, monkeypatch: pytest.MonkeyPatch
) -> None:
    l, st = market
    urls = []

    class Socket:
        def __enter__(self) -> Socket:
            return self

        def __exit__(self, *a: Any) -> None:
            pass

        def send(self, wire: str) -> None:
            assert wire in [encode(m) for m in st.messages]

        def recv(self, timeout: float) -> str:
            st.stop.set()
            return '{"channel":"pong"}'

    def connect(url: str, *, proxy: str | None = "external", **kw: Any) -> Socket:
        assert proxy is None and kw["ssl"].check_hostname and kw["compression"] is None
        urls.append(url)
        return Socket()

    monkeypatch.setattr(stream, "connect", connect)
    st._loop()
    assert urls == ["wss://api.hyperliquid-testnet.xyz/ws"]


def test_gap_detected_before_replacing_last_mark(market: tuple) -> None:
    l, st = market
    hello(l, st)
    assert st.reconciled(st.status(l.now)["revision"], l.now)
    l.tick(950)
    send(st, "l2Book", _depth_start(l.now)["s"])
    l.tick(60)
    price(st)
    now = st.status(l.now)
    assert now["current"] and now["gaps"] == 1 and not now["reconciled"]
    assert not st.permit(l.session)


def test_nested_web_data_and_busy_receive_clock(market: tuple) -> None:
    l, st = market
    hello(l, st)
    previous = l.now
    l.v.now += 4
    price(st)
    assert st.status(previous)["gaps"] == 0
    bad = {"user": "0x" + "ff" * 20, "isVault": False, "serverTime": l.now}
    with pytest.raises(Conflict, match="stream_owner_changed"):
        send(st, "webData3", {"user": l.target.owner, "userState": bad})
    assert not st.ready(l.now)
    with pytest.raises(Conflict, match="object_required"):
        send(st, "webData3", {**bad, "user": l.target.owner})


@pytest.mark.parametrize(
    "event", ["stop", "target", "before_fill", "unfilled", "partial"]
)
def test_crossing_while_entry_is_awaiting_proof(market: tuple, event: str) -> None:
    from decimal import Decimal

    l, st = market
    l.resume()
    if event == "unfilled":
        l.v.partial = Decimal(0)
    elif event == "partial":
        l.v.partial = Decimal("0.00013")
    l.runner.once(l.scan())
    assert not l.c.execute("SELECT 1 FROM pool_legs").fetchone()
    hello(l, st)
    assert st.reconciled(st.status(l.now)["revision"], l.now)
    l.tick(5 if event == "before_fill" else 50)
    seen = l.now
    price(st, "120001" if event == "target" else "94999")
    price(st)
    l.tick(80)
    st.drain(l.session)
    assert l.c.execute("SELECT at_ms FROM hl_crossings").fetchall() == [(seen,)]
    assert not l.c.execute("SELECT 1 FROM pool_exits").fetchone()
    l.v.partial = None
    l.tick()
    l.runner.once(urgent=True)
    due = l.c.execute("SELECT due_ms FROM pool_exits").fetchall()
    assert not l.c.execute("SELECT 1 FROM hl_crossings").fetchone()
    if event in {"before_fill", "unfilled"}:
        assert not due
        assert bool(l.v.net) == (event == "before_fill")
        return
    assert due == [(seen,)]
    l.tick()
    l.runner.once(urgent=True)
    assert not l.v.net


def _compressed(payload: Any) -> str:
    import base64
    import zlib

    encoder = zlib.compressobj(wbits=-15)
    return base64.b64encode(
        encoder.compress(encode(payload).encode()) + encoder.flush()
    ).decode()


def test_periodic_snapshot_and_top_only_advance_verified_clock(market: tuple) -> None:
    from forven.exchange.pool_live import ticker
    from forven.exchange.pool_live.transport import decode

    l, st = market
    st.budget = l.v.budget
    hello(l, st)
    frames = []

    class Socket:
        def send(self, v: str) -> None:
            frames.append(decode(v.encode()))

    ws = Socket()
    l.tick(410)
    st._supplement(ws)
    assert frames == [{"method": "subscribe", "subscription": ticker.TOPIC}]
    send(st, "subscriptionResponse", frames.pop())
    l.tick(182)
    send(st, "fastAssetCtxs", _compressed({"BTC": {"markPx": "99997"}}))
    assert st.status(l.now)["mark_ms"] == l.now - 182
    st._supplement(ws)
    assert frames == [{"method": "unsubscribe", "subscription": ticker.TOPIC}]
    send(st, "fastAssetCtxs", _compressed({"BTC": {"midPx": "99998"}}))
    send(st, "subscriptionResponse", frames.pop())
    assert st._marks["BTC"].price == 99997
    send(
        st,
        "bbo",
        {
            "coin": "BTC",
            "time": l.now,
            "bbo": [{"px": "99996", "sz": "1"}, {"px": "99998", "sz": "3"}],
        },
    )
    l.tick(500)
    assert st.ready(l.now)
    l.tick(330)
    assert not st.ready(l.now) and st.status(l.now)["gaps"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        "unexpected",
        "repeat",
        "stale",
        "absent",
        "base64",
        "wrong",
        "crossed",
        "zero",
        "incomplete",
    ],
)
def test_reject_bad_refresh_and_top(market: tuple, bad: str) -> None:
    from forven.exchange.pool_live import ticker

    l, st = market
    hello(l, st)
    ack = {"method": "subscribe", "subscription": ticker.TOPIC}
    with pytest.raises(Conflict):
        if bad in ("crossed", "zero", "incomplete"):
            top = [
                {"px": "99998", "sz": "1"},
                {
                    "px": "99997" if bad == "crossed" else "99999",
                    "sz": "0" if bad == "zero" else "1",
                },
            ]
            send(
                st,
                "bbo",
                {
                    "coin": "BTC",
                    "time": l.now,
                    "bbo": top[:1] if bad == "incomplete" else top,
                },
            )
        else:
            if bad != "unexpected":
                st._refresh = ticker.Refresh("opening", l.now)
                send(st, "subscriptionResponse", ack)
            if bad == "repeat":
                send(st, "subscriptionResponse", ack)
            if bad == "stale":
                l.tick(1020)
            payload = {
                "ETH" if bad == "absent" else "BTC": {
                    "markPx": "0" if bad == "wrong" else "100000"
                }
            }
            send(st, "fastAssetCtxs", "%%" if bad == "base64" else _compressed(payload))
    assert not st.ready(l.now)


def test_late_diff_cannot_refresh_another_generation(market: tuple) -> None:
    from forven.exchange.pool_live import ticker

    l, st = market
    hello(l, st)
    marks = st._marks.copy()
    times = st._confirmed.copy()
    l.tick(600)
    for phase in ("received", "closing", "idle", "opening"):
        st._refresh = ticker.Refresh(phase, l.now)
        send(st, "fastAssetCtxs", _compressed({"BTC": {"markPx": "1.50"}}))
        assert st._marks == marks and st._confirmed == times
    send(
        st,
        "subscriptionResponse",
        {"method": "subscribe", "subscription": ticker.TOPIC},
    )
    send(st, "fastAssetCtxs", _compressed({"BTC": {"markPx": "99990"}}))
    assert st._marks["BTC"].price == 99990
    assert st._confirmed["BTC"] == l.now


def _depth_start(now: int, n: int = 2) -> dict[str, Any]:
    return {
        "s": {
            "coin": "BTC",
            "time": now,
            "levels": [
                [{"px": str(100 - i), "sz": str(i + 1), "n": 2} for i in range(n)],
                [{"px": str(102 + i), "sz": str(i + 2), "n": 1} for i in range(n)],
            ],
        }
    }


def test_depth_keeps_changes_at_old_indices_and_freshness(market: tuple) -> None:
    l, st = market
    hello(l, st)
    send(st, "l2", _depth_start(l.now))
    l.tick(800)
    send(
        st,
        "l2",
        {
            "u": {
                "c": "BTC",
                "t": l.now,
                "r": [[0], [1]],
                "l": [
                    [{"p": "99", "s": "9"}, {"p": "98", "s": "2"}],
                    [{"p": "105", "s": "1"}],
                ],
            }
        },
    )
    assert st._depth["BTC"].bids == ((99, 9), (98, 2))
    assert st._depth["BTC"].asks == ((102, 2), (105, 1))
    l.tick(150)
    price(st)
    send(
        st,
        "l2",
        {
            "c": _compressed(
                {
                    "c": "BTC",
                    "t": l.now,
                    "l": [[{"p": "101", "s": "1"}], []],
                    "r": [[1], []],
                }
            )
        },
    )
    assert st._depth["BTC"].bids == ((101, 1), (99, 9))
    l.tick(200)
    assert st.ready(l.now)
    l.tick(801)
    price(st)
    assert not st.ready(l.now) and st.status(l.now)["gaps"] == 1
    st.disconnect()
    assert not st._depth


@pytest.mark.parametrize(
    "case",
    [
        "no_snapshot",
        "wrong_asset",
        "out_of_order",
        "repeated_snapshot",
        "unknown_index",
        "negative",
        "duplicate",
        "side_missing",
        "empty",
        "price_collision",
        "crossed",
        "zero",
        "oversized",
        "unsorted",
        "too_many",
        "precision",
        "truncated",
        "suffix",
        "extra_event",
    ],
)
def test_depth_invalidates_session_on_bad_book(market: tuple, case: str) -> None:
    import base64

    l, st = market
    hello(l, st)
    if case not in {"no_snapshot", "oversized", "unsorted"}:
        send(st, "l2", _depth_start(l.now, 20 if case == "too_many" else 2))
    update: dict[str, Any] = {"c": "BTC", "t": l.now, "r": [[], []], "l": [[], []]}
    msg: dict[str, Any] = {"u": update}
    if case == "wrong_asset":
        update["c"] = "LTC"
    if case == "out_of_order":
        update["t"] -= 1
    if case in {"repeated_snapshot", "oversized", "unsorted"}:
        msg = _depth_start(l.now, 21 if case == "oversized" else 2)
        if case == "unsorted":
            msg["s"]["levels"][0].reverse()
    if case in {"unknown_index", "negative", "duplicate", "empty"}:
        update["r"][0] = {
            "unknown_index": [2],
            "negative": [-1],
            "duplicate": [1, 1],
            "empty": [0, 1],
        }[case]
    if case == "side_missing":
        update["l"] = [[]]
    if case in {"price_collision", "crossed", "zero", "too_many"}:
        update["l"][0] = [
            {
                "p": "103" if case == "crossed" else "101",
                "s": "0" if case == "zero" else "1",
            }
        ] * (2 if case == "price_collision" else 1)
    if case in {"truncated", "suffix"}:
        buf = base64.b64decode(_compressed(update))
        msg = {
            "c": base64.b64encode(
                buf[:-1] if case == "truncated" else buf + b"extra"
            ).decode()
        }
    if case == "extra_event":
        msg.update(_depth_start(l.now))
    with pytest.raises(Conflict):
        if case == "precision":
            st.disconnect()
            send(
                st,
                "subscriptionResponse",
                {
                    "method": "subscribe",
                    "subscription": {"type": "l2", "c": "BTC", "s": 3, "m": None},
                },
            )
        else:
            send(st, "l2", msg)
    assert not st.ready(l.now) and not st._depth


def test_accept_exact_depth_ack_with_venue_defaults(market: tuple) -> None:
    _, st = market
    send(
        st,
        "subscriptionResponse",
        {
            "method": "subscribe",
            "subscription": {"type": "l2", "c": "BTC", "s": None, "m": None},
        },
    )
    assert st._acks == {
        encode({"method": "subscribe", "subscription": {"type": "l2", "c": "BTC"}})
    }


@pytest.mark.parametrize(
    "damage",
    ["missing_size", "empty", "crossed", "count", "zero_size", "reordered", "outside"],
)
def test_invalid_snapshot_does_not_extend_feed(market: tuple, damage: str) -> None:
    l, st = market
    hello(l, st)
    l.tick(450)
    book = _depth_start(l.now)["s"]
    if damage == "missing_size":
        del book["levels"][0][0]["sz"]
    elif damage == "empty":
        book["levels"] = [[{}], [{}]]
    elif damage == "crossed":
        book["levels"][0][0]["px"] = "102"
    elif damage == "count":
        book["levels"].pop()
    elif damage == "zero_size":
        book["levels"][1][-1]["sz"] = "0"
    elif damage == "reordered":
        book["levels"][0].reverse()
    else:
        book["coin"] = "ADA"
    with pytest.raises(Conflict):
        send(st, "l2Book", book)
    assert not st.ready(l.now) and not st._books
