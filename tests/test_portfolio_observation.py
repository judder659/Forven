"""Real scanner hooks on isolated ledgers. No broker credentials or transport."""

from __future__ import annotations

import json
from collections import OrderedDict
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from forven import scanner
from forven.db import get_db, get_db_best_effort, kv_set
from forven.portfolio import book, execution, observation
from forven.portfolio.execution import (
    Execution,
    Fill,
    arrival,
    clean_receipt,
    record_book,
    shortfall,
)
from tests.test_live_portfolio_budget import _insert_open


@pytest.mark.parametrize("side,mult", [("buy", 1), ("sell", -1)])
def test_delay_fill_and_missed_costs_are_signed(side: str, mult: int) -> None:
    fill = Fill(
        fill_id="1",
        at_ms=1,
        received_ms=2,
        price=100 + mult * 0.20,
        units=6,
        fee_usd=".35",
        rebate_usd=".05",
    )
    order = Execution(
        side=side,
        phase="entry",
        approved=10,
        decision_mid=100,
        arrival_mid=100 + mult * 0.1,
        horizon_mid=100 + mult * 0.5,
        fills=(fill, fill.model_copy(update={"received_ms": 9})),
        terminal=True,
        markout_mid=100,
    )
    assert shortfall(order) == {
        "filled_units": "6",
        "unfilled_units": "4",
        "delay_usd": "0.6",
        "fill_usd": "0.6",
        "fees_usd": "0.3",
        "unfilled_usd": "2",
        "shortfall_usd": "3.5",
        "shortfall_bps": "35",
        "markout_usd": "-1.2",
    }
    for key in ("arrival_mid", "decision_mid", "horizon_mid", "terminal"):
        assert shortfall(order.model_copy(update={key: None}))["shortfall_bps"] is None
    assert (
        shortfall(order.model_copy(update={"horizon_mid": 100 - mult, "fills": ()}))[
            "shortfall_usd"
        ]
        == "-10"
    )
    with pytest.raises(ValueError, match="overfill"):
        shortfall(order.model_copy(update={"approved": 1}))
    with pytest.raises(ValueError, match="fill_conflict"):
        shortfall(
            order.model_copy(
                update={"fills": (fill, fill.model_copy(update={"units": Decimal(3)}))}
            )
        )


def test_instrumentation_whitelists_only_valid_quotes() -> None:
    levels = {"px": 100, "sz": 1}
    with arrival() as first:
        record_book(levels, levels, 10)
        with arrival() as second:
            record_book(levels, levels, None)
    assert not second and first["arrival_quote"]["bid"] == "100"
    assert clean_receipt(
        {**first, "submitted_ms": 123, "token": "secret", "limit": float("inf")}
    ) == {
        **first,
        "submitted_ms": 123,
    }


@pytest.fixture
def book_clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    clock = SimpleNamespace(ms=1_800_000_000_000)

    def now_ns() -> int:
        return clock.ms * 1_000_000

    clock.time_ns = clock.monotonic_ns = now_ns
    monkeypatch.setattr(execution, "time", clock)
    monkeypatch.setattr(execution, "_recent", OrderedDict())
    return clock


@pytest.mark.parametrize("advance", ["event", "monotonic"])
def test_order_quote_expires_after_two_seconds_on_either_clock(
    book_clock: SimpleNamespace, advance: str,
) -> None:
    received = book_clock.ms
    with arrival() as observed:
        record_book({"px": 99, "sz": 1}, {"px": 101, "sz": 1}, received, asset="BTC")
        book_clock.ms += 2_000
        assert execution.require_arrival(observed, "BTC", received + 2_000).bid == 99
        if advance == "monotonic":
            book_clock.ms += 1
        now = received + (2_001 if advance == "event" else 2_000)
        with pytest.raises(ValueError, match="arrival_quote_unavailable"):
            execution.require_arrival(observed, "BTC", now)


@pytest.mark.parametrize(
    "replacement", ["stale", "missing", "future", "invalid", "empty"]
)
def test_second_book_cannot_reuse_first_verification(
    book_clock: SimpleNamespace, replacement: str
) -> None:
    ask = {"px": 101, "sz": 1}
    with arrival() as observed:
        record_book({"px": 99, "sz": 1}, ask, book_clock.ms, asset="BTC")
        first = observed["arrival_quote"]
        book_clock.ms += execution.MAX_BOOK_AGE_MS // 2
        assert execution.require_arrival(observed, "BTC", book_clock.ms).bid == 99

        at = {
            "stale": book_clock.ms - execution.MAX_BOOK_AGE_MS - 1,
            "missing": None,
            "future": book_clock.ms + 1,
        }.get(replacement, book_clock.ms)
        bid = {"px": 100, "sz": 0 if replacement == "empty" else 1}
        if replacement == "invalid":
            bid.pop("px")
        record_book(bid, ask, at, asset="BTC")
        with pytest.raises(ValueError, match="arrival_quote_unavailable"):
            execution.require_arrival(observed, "BTC", book_clock.ms)
        assert observed.get("arrival_quote") != first
        assert execution.latest_quote("mainnet", "BTC", book_clock.ms) == first

        record_book({"px": 100, "sz": 1}, ask, book_clock.ms, asset="BTC")
        assert execution.require_arrival(observed, "BTC", book_clock.ms).bid == 100
        assert observed["arrival_quote"]["bid"] == "100"


def test_book_replacement_is_scoped_to_request_and_asset(
    book_clock: SimpleNamespace,
) -> None:
    bid, ask = {"px": 99, "sz": 1}, {"px": 101, "sz": 1}
    stale = book_clock.ms - execution.MAX_BOOK_AGE_MS - 1
    with arrival() as outer:
        record_book(bid, ask, book_clock.ms, asset="BTC")
        first = outer["arrival_quote"]
        with arrival() as inner:
            record_book(bid, ask, book_clock.ms, asset="BTC")
            record_book(bid, ask, stale, asset="BTC")
        with pytest.raises(ValueError, match="arrival_quote_unavailable"):
            execution.require_arrival(inner, "BTC", book_clock.ms)
        record_book(bid, ask, stale, asset="ETH")
        assert outer["arrival_quote"] == first
        record_book({"px": 100, "sz": 1}, ask, book_clock.ms, asset="ETH")
        assert execution.latest_quote("mainnet", "ETH", book_clock.ms)["bid"] == "100"
        assert outer["arrival_quote"] == first
        assert execution.require_arrival(outer, "BTC", book_clock.ms).bid == 99
        with pytest.raises(ValueError, match="arrival_quote_unavailable"):
            execution.require_arrival(outer, "ETH", book_clock.ms)


def state(at: int) -> dict:
    return {
        "running": True,
        "account_equity": 1000,
        "last_prices": {"BTC": 100},
        "last_tick_ts": at,
        "exchange_account": {
            "network": "testnet",
            "account_scope": "fake",
            "source": "exchange",
            "synced_at": at,
            "accountValue": 1000,
        },
        "account_equity_synced_at": at,
        "exchange_positions_synced_at": at,
    }


def test_book_reservations_staleness_and_scope(forven_db: object) -> None:
    at = 1_780_000_000
    with get_db() as conn:
        missing = book.read(conn, now_ms=at * 1000)
        assert not missing["available"] and missing["budget"]["remaining_usd"] is None
    kv_set("daemon_state", state(at))
    with get_db() as conn:
        _insert_open(conn, "A", "BTC", "short", 98, 2, 102)
        _insert_open(conn, "B", "BTC", "long", 100, 3, 99)
        conn.execute("UPDATE trades SET fill_entry_price=98 WHERE id='A'")
        pending = book.read(conn, now_ms=at * 1000)
        assert (
            pending["budget"]["open_usd"] == "8"
            and pending["budget"]["reserved_usd"] == "3"
        )
        assert (
            pending["budget"]["remaining_usd"] is None
            and "submission_unknown" in pending["reasons"]
        )
        conn.execute("UPDATE trades SET fill_entry_price=100 WHERE id='B'")
        before = conn.total_changes
        filled = book.read(conn, now_ms=at * 1000)
        assert filled["available"] and filled["budget"]["open_usd"] == "11"
        assert (
            filled["budget"]["forward_usd"] == "7"
            and filled["budget"]["remaining_usd"] == "39"
        )
        assert filled["assets"][0]["signed_units"] == "1"
        assert filled["assets"][0]["venue_units"] is None
        assert (
            sum(
                float(g["risk_usd"])
                for g in filled["groups"]
                if g["dimension"] == "asset"
            )
            == 11
        )
        late = book.read(conn, now_ms=(at + 3600) * 1000)
        assert not late["available"] and late["budget"]["forward_usd"] is None
        assert conn.total_changes == before


def test_candidate_before_sizing_is_retained_when_no_trade_opens(
    forven_db: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scanner, "_live_size_step", lambda *args: 0.1)
    strat = {
        "asset": "BTC",
        "type": "trend",
        "timeframe": "1h",
        "secret": "no-key",
        "params": {"execution_profile": {"sizing_mode": "fixed", "private": "no-key"}},
    }
    row = {
        "strategy_id": "S1",
        "strategy": strat,
        "signal": {"entry_signal": True, "price": 2, "secret": "no-key"},
    }
    with observation.observe({"S1", "MISSING"}, [row], get_db_best_effort):
        observation.note(
            "candidate",
            "S1",
            strat,
            "BTC",
            "short",
            "bar",
            {"stop_price": 2.18},
            2,
            40,
            1,
            "kernel",
        )
        qty, reason = scanner._strict_live_size(
            "BTC", 3.5, 14, 2, probation={}, sid="S1", side="short", stop=2.18
        )
        assert qty is None and "below_minimum" in reason
        observation.note("report", "S1", {"execution_decision": "skipped"}, ["skipped"])
    with get_db() as conn:
        batch = conn.execute("SELECT * FROM portfolio_batches").fetchone()
        assert not batch["complete"] and json.loads(batch["summary"])["missing"] == [
            "MISSING"
        ]
        payload = conn.execute("SELECT payload FROM portfolio_decisions").fetchone()[0]
        inputs = conn.execute("SELECT payload FROM portfolio_inputs").fetchone()[0]
        assert "no-key" not in inputs + payload
        decision = json.loads(payload)
        assert decision["outcome"] == "skipped" and decision["reasons"] == [
            "below_minimum"
        ]
        assert decision["minimum_units"] == "5" and decision["full_units"] == "14"
        for table in ("portfolio_reservations", "trades", "portfolio_positions"):
            assert not conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_observer_io_failure_cannot_block_incumbent_or_hide_its_error(
    forven_db: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(book, "read", Mock(side_effect=OSError("unavailable")))
    actual = Mock()
    with (
        pytest.raises(RuntimeError, match="owner failure"),
        observation.observe({"S1"}, [], get_db_best_effort),
    ):
        actual()
        raise RuntimeError("owner failure")
    actual.assert_called_once_with()


def test_observer_links_only_its_own_trade_and_reports_unknown_size(
    forven_db: object,
) -> None:
    signal = {
        "stop_loss_price": 99,
        "portfolio_execution": {"ack_ms": 10, "secret": "hidden"},
    }
    with observation.observe({"S1"}, [], get_db_best_effort):
        observation.note(
            "candidate", "S1", {}, "BTC", "long", "bar", {}, 100, 50, 1, "kernel"
        )
        tid = scanner._open_trade_db("S1", "BTC", "long", 100, 1, 0.01, 1, signal)
        observation.note("report", "S1", {}, [])
    assert "portfolio_decision_id" not in signal
    with get_db() as conn:
        data = json.loads(
            conn.execute("SELECT payload FROM portfolio_decisions").fetchone()[0]
        )
        assert data["trade_id"] == tid and data["outcome"] == "pending"
        assert data["execution"] == {"ack_ms": 10}
        sd = json.loads(
            conn.execute(
                "SELECT signal_data FROM trades WHERE id=?", (tid,)
            ).fetchone()[0]
        )
        assert data["decision_id"] == sd["portfolio_decision_id"]


def test_first_decision_and_arrival_books_are_distinct_and_never_backfilled(
    forven_db: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    now = time.time_ns() // 1_000_000
    source = state(now / 1000)
    source["exchange_account"]["network"] = "mainnet"
    kv_set("daemon_state", source)
    monkeypatch.setattr(execution, "_recent", OrderedDict())

    def remember(bid: int, ms: int) -> None:
        record_book({"px": bid, "sz": 20}, {"px": bid + 1, "sz": 21}, ms, asset="BTC")

    with observation.observe({"S1", "S2"}, [], get_db_best_effort):
        observation.note(
            "candidate", "S1", {}, "BTC", "long", "bar", {}, 100, 50, 1, "kernel"
        )
        remember(99, now - 20)
        observation.note(
            "candidate", "S2", {}, "BTC", "long", "bar", {}, 100, 50, 1, "kernel"
        )
        remember(100, now - 10)
        remember(102, now - 15)
        for sid in ("S1", "S2"):
            observation.note(
                "sized", sid, "BTC", "long", 1, 1, 100, 95, 0.01, 1, None, 102, 102
            )
            observation.note("report", sid, {}, [])
        with arrival() as observed:
            remember(101, now)
        assert observed["arrival_quote"]["bid"] == "101"
    with get_db() as conn:
        data = [
            json.loads(r[0])
            for r in conn.execute(
                "SELECT payload FROM portfolio_decisions ORDER BY strategy_id"
            )
        ]
    assert data[0]["first_quote"] is None
    assert data[1]["first_quote"]["bid"] == "99"
    assert all(item["decision_quote"]["bid"] == "100" for item in data)
    for network, asset, ms in (
        ("mainnet", "BTC", now - 50),
        ("testnet", "BTC", now + 200),
        ("mainnet", "ETH", now + 200),
        ("mainnet", "BTC", now + execution.MAX_BOOK_AGE_MS + 1),
    ):
        assert execution.latest_quote(network, asset, ms) is None


@pytest.mark.parametrize("side,sign", [("long", 1), ("short", -1)])
def test_market_evidence_shows_signed_costs_without_fabricating_missing_fees(
    side: str, sign: int
) -> None:
    from forven.portfolio.execution import benchmarks

    def quote(px: int, timestamp: int) -> dict:
        return dict(
            at_ms=timestamp,
            received_ms=timestamp + 5,
            bid=px - 0.1,
            ask=px + 0.1,
            bid_units=2,
            ask_units=3,
        )

    decision = dict(
        side=side,
        first_quote=quote(96, 10),
        known_ms=20,
        decision_quote=quote(100, 50),
        decision_ms=60,
    )
    order = dict(
        submitted_ms=110, arrival_quote=quote(101, 100), filled_units=3, fill_price=103
    )
    evidence = benchmarks(decision, None, {}, [], live=True, order=order)
    assert [point["quote"]["mid"] for point in evidence["stages"]] == [
        "96",
        "100",
        "101",
    ]
    assert evidence["costs"] == {
        "delay_usd": str(sign * 3),
        "fill_usd": str(sign * 6),
        "fees_usd": None,
        "shortfall_usd": None,
        "unfilled_usd": None,
        "markout_usd": None,
    }
    decision.update(known_ms=12, decision_ms=49)
    unknown = benchmarks(decision, None, {}, [], live=True, order=order)
    assert (
        unknown["stages"][0]["quote"] is None and unknown["stages"][1]["quote"] is None
    )
    assert unknown["costs"]["delay_usd"] is None and unknown["costs"][
        "fill_usd"
    ] == str(sign * 6)


@pytest.mark.parametrize("quiet", [True, False])
def test_stress_hold_display_uses_final_decision_without_mutating_raw_signal(
    forven_db: object, quiet: bool,
) -> None:
    from forven.db import record_signal_result

    reason = "shared pool: total open risk under stress $26.39 exceeds $25.10"
    eid = record_signal_result(
        "S1", "BTC", "evaluate" if quiet else "entry", matched=not quiet,
        block_reason="no_signal" if quiet else reason,
    )
    assert eid
    rows = [{"strategy_id": "S1", "strategy": {"asset": "BTC"}, "evaluation_result_id": eid}]
    with observation.observe({"S1"}, rows, get_db_best_effort):
        observation.note("candidate", "S1", {}, "BTC", "long", "bar", {}, 100, 50, 1, "kernel")
        observation.note("report", "S1", {}, [f"BLOCKED BTC live — {reason} PRIVATE"])
    with get_db() as conn:
        raw = conn.execute("SELECT block_reason FROM scanner_signal_results WHERE id=?", (eid,)).fetchone()
        assert raw[0] == ("no_signal" if quiet else reason)
        shown = conn.execute(
            "SELECT block_reason,signal_type,executed FROM scanner_execution_results WHERE strategy_id='S1'"
        ).fetchall()
        assert [tuple(row) for row in shown] == [(reason, "entry", 0)]
        assert conn.execute("SELECT count(*) FROM portfolio_scan_refusals").fetchone()[0] == int(quiet)
