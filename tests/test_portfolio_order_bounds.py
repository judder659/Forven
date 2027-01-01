"""Recording fakes at the adapter boundary, including a quote change and retry."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import scanner
from forven.db import get_db
from forven.exchange import entry_guard, hyperliquid as hl, risk
from forven.execution_results import definitive_open_refusal
from tests.test_live_portfolio_budget import _insert_open
from tests.live_authorization import authorize_full_size
from tests.test_bot_live_open_integrity import armed as armed, _attempt as attempt_bot

_execute_direct = scanner._execute_direct
_real_ceiling = risk.check_live_strategy_ceiling
_real_budget = risk.check_live_portfolio_budget


@pytest.fixture
def venue(monkeypatch: pytest.MonkeyPatch, forven_db: object) -> Mock:
    from forven import daemon
    from forven.db import kv_set
    from tests.portfolio_fixtures import verified_mainnet
    import time

    account = verified_mainnet(time.time(), 10000)
    kv_set("daemon_state", account)
    monkeypatch.setattr(daemon, "account_scope", lambda testnet: "verified")
    client = Mock(base_url="fake")
    client.bulk_orders.return_value = {
        "status": "ok",
        "response": {
            "data": {
                "statuses": [
                    {"filled": {"oid": 11, "avgPx": "100", "totalSz": "1"}},
                    {"resting": {"oid": 12}},
                ]
            }
        },
    }
    monkeypatch.setattr("forven.sim.clock.is_sim_active", lambda: False)
    from forven.exchange import liquidity

    monkeypatch.setattr(liquidity, "_guard_enabled", lambda settings: True)
    monkeypatch.setattr(
        liquidity, "fetch_asset_ctx", lambda asset: {"dayNtlVlm": "2000000000"}
    )
    monkeypatch.setattr(
        liquidity,
        "_post_info",
        lambda query: {
            "coin": "BTC",
            "time": time.time_ns() // 1_000_000,
            "levels": [[{"px": "99.99", "sz": "100"}], [{"px": "100.01", "sz": "100"}]],
        },
    )
    monkeypatch.setattr(hl, "_assert_execution_allowed", lambda *args: None)
    monkeypatch.setattr(hl, "_effective_testnet", lambda value: value)
    monkeypatch.setattr(
        hl, "_exchange_for_trading", lambda *args, **kwargs: (client, object(), "local")
    )
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: "local")
    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {"BTC": 3})
    monkeypatch.setattr(hl, "get_all_mids", lambda testnet: {"BTC": 100.0})
    monkeypatch.setattr(scanner, "_get_real_account_equity", lambda: 10000)
    monkeypatch.setattr(risk, "is_trading_allowed", lambda: (True, "ok"))
    return client


@pytest.fixture
def quote_clock(venue: Mock, monkeypatch: pytest.MonkeyPatch) -> Mock:
    return _pin_quote_clock(monkeypatch)


def _pin_quote_clock(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Drive event and receipt age independently of wall time spent in test setup."""
    import time
    from forven.exchange import liquidity
    from forven.portfolio import execution

    # Only pin the recording venue and the book checks. Other fixtures may
    # still be establishing account state after the quote clock starts.
    clock = Mock(wraps=time)
    clock.time_ns.return_value = time.time_ns()
    clock.monotonic_ns.return_value = time.monotonic_ns()
    monkeypatch.setattr(hl, "time", clock)
    monkeypatch.setattr(execution, "time", clock)
    monkeypatch.setattr(execution, "_recent", execution._recent.copy())
    book = liquidity._post_info

    def recorded_book(query: dict) -> dict:
        return {**book(query), "time": clock.time_ns() // 1_000_000}

    monkeypatch.setattr(liquidity, "_post_info", recorded_book)
    return clock


def _terms(direction: str = "long") -> dict:
    return dict(
        trade_id="T1",
        asset="BTC",
        direction=direction,
        strategy_id="S1",
        units=1,
        reference=100,
        stop=95 if direction == "long" else 105,
        testnet=False,
        vault=None,
        netted=False,
    )


@pytest.mark.parametrize("direction,mid", [("long", 100.2), ("short", 99.8)])
def test_repriced_order_cannot_escape_collar(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, direction: str, mid: float
) -> None:
    bound = hl.strict_bound(**_terms(direction))
    monkeypatch.setattr(hl, "get_all_mids", lambda network: {"BTC": mid})
    result = hl.market_order(
        "BTC", direction, 1, float(bound.stop), testnet=False, entry_bound=bound
    )
    assert "price_bound_exceeded" in definitive_open_refusal(result)
    venue.bulk_orders.assert_not_called()


@pytest.mark.parametrize(
    "fault,code",
    [
        ("size", "size_changed"),
        ("missing", "entry_bound_missing"),
        ("stop", "stop_changed"),
        ("metadata", "precision_unknown"),
        ("network", "account_changed"),
        ("expiry", "decision_expired"),
        ("wallet", "account_changed"),
        ("side", "intent_changed"),
        ("minimum", "below_minimum"),
        ("trade", "reservation_missing"),
    ],
)
def test_exact_order_veto(
    venue: Mock, forven_db: object, fault: str, code: str
) -> None:
    bound = hl.strict_bound(**_terms())
    bound = replace(
        bound,
        **{
            "metadata": {"decimals": 1},
            "network": {"testnet": True},
            "expiry": {"expires_at": 0},
            "wallet": {"account_tag": "other"},
            "side": {"buy": False},
        }.get(fault, {}),
    )
    result = hl.market_order(
        "BTC",
        "long",
        {"size": 1.1, "minimum": 0.01}.get(fault, 1),
        94 if fault == "stop" else 95,
        testnet=False,
        entry_bound=None if fault == "missing" else bound,
    )
    assert code in definitive_open_refusal(result)
    venue.bulk_orders.assert_not_called()


def test_checked_single_entry_reaches_fake_sdk_once(
    venue: Mock, forven_db: object
) -> None:
    authorize_full_size("S1")
    tid = scanner._open_trade_db(
        "S1",
        "BTC",
        "long",
        100,
        1,
        0.01,
        1,
        {
            "stop_loss_price": 95,
            "entry_finalization_state": "order_pending",
            "portfolio_signal_bar": "2026-10-02T12:00:00Z",
            "portfolio_timeframe": "4h",
        },
        execution_type="live",
    )
    risk.register(tid, "BTC", "long", "S1", 0.01, 100, execution_type="live")
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    venue.update_leverage.return_value = {"status": "ok"}
    assert hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound) == {
        "status": "ok"
    }
    result = hl.market_order(
        "BTC",
        "long",
        1,
        95,
        testnet=False,
        entry_bound=bound,
        idempotency_key=f"{tid}:open",
    )
    assert result["entry_price"] == 100 and result["filled_size"] == 1
    orders = venue.bulk_orders.call_args.args[0]
    assert orders[0]["limit_px"] == 102 and orders[1]["reduce_only"]
    with get_db() as conn:
        conn.execute("UPDATE trades SET size=2 WHERE id=?", (tid,))
    invalid = hl.market_order("BTC", "long", 1, 95, testnet=False, entry_bound=bound)
    assert "intent_changed" in definitive_open_refusal(invalid)
    assert venue.bulk_orders.call_count == 1


def test_close_through_zero_is_not_an_unreserved_entry(venue: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import live_netting
    from forven.db import kv_set

    live_netting._ensure_schema()
    kv_set(live_netting.SETTINGS_KV_KEY, {"live_netting_enabled": True})
    monkeypatch.setattr(hl, "resolve_configured_testnet", lambda default_testnet=True: False)
    monkeypatch.setattr(hl, "get_positions", lambda **kw: {"positions": []})
    with get_db() as conn:
        _insert_open(conn, "shared", "BTC", "long", 100, 1)
        _insert_open(conn, "peer", "BTC", "short", 100, 1)
        conn.execute("UPDATE trades SET fill_entry_price=100 WHERE id IN ('shared','peer')")
    with get_db() as conn:
        conn.execute("BEGIN")
        crossing_book = live_netting.shared_close_inventory(conn, "BTC", "shared", 1, 0.0, False, side=1)
    # The netting exit posts a single IOC. No new protective order is submitted.
    venue.bulk_orders.return_value["response"]["data"]["statuses"] = [
        {"filled": {"oid": 11, "avgPx": "100", "totalSz": "1"}},
    ]
    adjustment = entry_guard.NettingAdjustment(
        "BTC",
        "sell",
        1,
        False,
        "close",
        "close-id",
        entry_guard.account_tag("local"),
    )

    def submit(side: str, size: float, lot: tuple[str, float] | None = ("shared", 1)) -> dict:
        return hl.market_order(
            "BTC",
            side,
            size,
            testnet=False,
            maintenance=adjustment,
            idempotency_key="close-id",
            close_lot=lot,
            crossing_book=crossing_book,
        )

    assert definitive_open_refusal(submit("sell", 1))
    with entry_guard.maintenance_scope(adjustment):
        assert definitive_open_refusal(submit("sell", 1, None))
        result = submit("sell", 1)
        assert result["filled_size"] == 1
        assert result["maker_close_client_id"] == str(venue.bulk_orders.call_args.args[0][0]["cloid"])
        assert submit("sell", 1)["execution_mode"] == "maker_unconfirmed"
        for side, size in (("buy", 1), ("sell", 2)):
            assert definitive_open_refusal(submit(side, size))
    assert definitive_open_refusal(submit("sell", 1))
    assert venue.bulk_orders.call_count == 1


def test_exposure_errors_are_unknown_at_every_gate(
    forven_db: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert risk.live_portfolio_exposure()["available"]
    monkeypatch.setattr(
        "forven.portfolio.guards.open_rows",
        Mock(side_effect=OSError("disk read error")),
    )
    assert risk.live_portfolio_exposure()["total_risk_usd"] is None
    summary = risk.live_portfolio_budget_snapshot(1000)
    assert not summary["available"] and summary["total_open_risk_usd"] is None
    assert summary["total_open_risk_used_frac"] is None
    ok, reason = risk.check_live_portfolio_budget(
        "BTC", "long", add_risk_usd=1, add_notional_usd=10, equity=1000
    )
    assert not ok and "book_unavailable" in reason


def test_sub_cent_amounts_cannot_round_the_book_into_compliance(
    forven_db: object,
) -> None:
    with get_db() as conn:
        _insert_open(conn, "T1", "ETH", "long", 100, 1, 95.996)
    ok, reason = risk.check_live_portfolio_budget(
        "BTC", "long", add_risk_usd=0.999, add_notional_usd=10, equity=100
    )
    assert not ok and "total open risk" in reason


def test_invalid_position_and_missing_stop_are_not_available(forven_db: object) -> None:
    with get_db() as conn:
        _insert_open(conn, "T1", "ETH", "long", 100, 1)
    assert risk.live_portfolio_exposure()["reason"] == "protection_unknown"
    with get_db() as conn:
        conn.execute("UPDATE trades SET size=-2 WHERE id='T1'")
    assert risk.live_portfolio_exposure()["reason"] == "book_incomplete"


def _registered(**evidence: object) -> str:
    authorize_full_size("S1")
    tid = scanner._open_trade_db(
        "S1",
        "BTC",
        "long",
        100,
        1,
        0.01,
        1,
        {
            "stop_loss_price": 95,
            "entry_finalization_state": "order_pending",
            "portfolio_signal_bar": "2026-10-02T12:00:00Z",
            "portfolio_timeframe": "4h",
            **evidence,
        },
        execution_type="live",
    )
    risk.register(tid, "BTC", "long", "S1", 0.01, 100, execution_type="live")
    return tid


@pytest.mark.parametrize(
    "change",
    [
        "size",
        "gate",
        "registration",
        "stale",
        "routing",
        "equity",
        "stale_reconciliation",
        "network",
    ],
)
def test_pre_leverage_checks_use_registered_terms_and_current_wallet(
    venue: Mock,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    from forven.db import kv_get, kv_set

    tid = _registered()
    if change == "gate":
        monkeypatch.setattr(
            "forven.probation.entry_permission", lambda sid: ("demoted", 0, None)
        )
    elif change == "registration":
        risk.release(tid)
    else:
        state = kv_get("daemon_state")
        state["exchange_account"].update(
            {
                "stale": {"synced_at": 1},
                "routing": {"account_scope": "changed"},
                "equity": {"accountValue": 1},
                "network": {"network": "testnet"},
            }.get(change, {})
        )
        if change == "stale_reconciliation":
            state["exchange_positions_synced_at"] = 1
        kv_set("daemon_state", state)
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    with pytest.raises(scanner.LiveOpenRefused):
        scanner._execute_direct(
            "open",
            tid,
            "S1",
            "BTC",
            "long",
            1.1 if change == "size" else 1,
            100,
            stop_loss=95,
        )
    venue.update_leverage.assert_not_called()
    venue.bulk_orders.assert_not_called()


def test_same_trade_cannot_cross_two_signers_or_retry_a_lost_response(
    venue: Mock,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    venue.update_leverage.return_value = {"status": "ok"}
    assert hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound) == {
        "status": "ok"
    }
    start = Barrier(2)
    venue.bulk_orders.side_effect = TimeoutError("response lost")

    def send(_: int) -> str:
        start.wait(timeout=5)
        try:
            result = hl.market_order(
                "BTC",
                "long",
                1,
                95,
                testnet=False,
                entry_bound=bound,
                idempotency_key=f"{tid}:open",
            )
        except TimeoutError:
            return "unknown"
        assert not definitive_open_refusal(result)
        return "duplicate" if "claimed" in str(result.get("error")) else "unexpected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(send, [0, 1])) == ["duplicate", "unknown"]
    venue.bulk_orders.assert_called_once()
    with get_db() as conn:
        claim = conn.execute(
            "SELECT * FROM portfolio_strict_submissions WHERE trade_id=?", (tid,)
        ).fetchone()
        assert (claim["units"], claim["price_limit"], claim["reserved_usd"]) == (
            "1",
            "102",
            "7",
        )
        assert (
            conn.execute("SELECT status FROM trades WHERE id=?", (tid,)).fetchone()[0]
            == "OPEN"
        )
        assert conn.execute(
            "SELECT 1 FROM portfolio_positions WHERE trade_id=?", (tid,)
        ).fetchone()


def test_valid_registered_entry_passes_both_risk_checks(
    venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = _registered()
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    venue.update_leverage.return_value = {"status": "ok"}
    result = scanner._execute_direct(
        "open", tid, "S1", "BTC", "long", 1, 100, stop_loss=95
    )
    assert result["filled_size"] == 1 and result["entry_price"] == 100
    venue.update_leverage.assert_called_once()
    venue.bulk_orders.assert_called_once()


@pytest.mark.parametrize("netted", [True, False])
def test_protective_edits_cannot_clear_or_overspend_but_tightening_is_preserved(
    venue: Mock,
    monkeypatch: pytest.MonkeyPatch,
    netted: bool,
) -> None:
    import json
    import time
    from fastapi import HTTPException
    from forven.api_domains import paper_control as pc
    from forven.db import kv_get, kv_set

    state = kv_get("daemon_state")
    state["last_mark_check_at"] = time.time()
    kv_set("daemon_state", state)
    tid = _registered()
    with get_db() as conn:
        conn.execute(
            "UPDATE trades SET fill_entry_price=100,signal_data=? WHERE id=?",
            (
                json.dumps(
                    {
                        "stop_loss_price": 95,
                        "netting": netted,
                        "netting_account": "scope",
                    }
                ),
                tid,
            ),
        )
        trade = dict(conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone())
    monkeypatch.setattr(pc, "_live_testnet", lambda: False)
    if netted:
        from forven import live_netting as net

        with pytest.raises(HTTPException, match="reconciliation_stale"):
            pc._check_stop_change(trade, 93)
        net._ensure_schema()
        net._save_stop(
            "BTC",
            oid="77",
            direction="long",
            size=1,
            price=94,
            error=None,
            testnet=False,
            account="scope",
            rows=net.open_rows("BTC"),
        )
        kv_set(
            net.SWEEP_KV_KEY,
            {
                "at": time.time(),
                "positions": {"BTC": 1},
                "resting_stops": {"BTC": "77"},
                "resting_stop_ticks": {"BTC": {"oid": "77", "price": "94", "size_decimals": 5}},
                "network": "mainnet",
                "account": "scope",
            },
        )
    budget = Mock(return_value=(False, "no capacity"))
    monkeypatch.setattr(risk, "check_live_portfolio_budget", budget)
    with pytest.raises(HTTPException, match="protective stop"):
        pc._check_stop_change(trade, None)
    pc._check_stop_change(trade, 96)
    budget.assert_not_called()
    with pytest.raises(HTTPException, match="no capacity"):
        pc._check_stop_change(trade, 93)
    assert budget.call_args.kwargs["add_risk_usd"] == 7
    assert budget.call_args.kwargs["exclude_trade_ids"] == {tid}
    budget.return_value = (True, "ok")
    pc._check_stop_change(trade, 94)
    monkeypatch.setattr(risk, "is_trading_allowed", lambda: (False, "halt"))
    pc._check_stop_change(trade, 97)
    with pytest.raises(HTTPException, match="trading_halted"):
        pc._check_stop_change(trade, 94)


@pytest.mark.parametrize(
    "ack", [None, {}, {"status": "unknown"}, {"status": "err"}, 1, True]
)
def test_no_order_without_positive_leverage_receipt(venue: Mock, ack: object) -> None:
    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})

    def place() -> dict:
        return hl.market_order(
            "BTC",
            "long",
            1,
            95,
            testnet=False,
            entry_bound=bound,
            idempotency_key=f"{tid}:open",
        )

    assert "leverage_not_confirmed" in definitive_open_refusal(place())
    venue.update_leverage.return_value = ack
    assert hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound).get("error")
    assert "leverage_not_confirmed" in definitive_open_refusal(place())
    venue.bulk_orders.assert_not_called()


def test_concurrent_leverage_is_claimed_once_and_pending_book_includes_limit_risk(
    venue: Mock,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from forven.portfolio import book

    tid = _registered()
    bounds = [hl.strict_bound(**{**_terms(), "trade_id": tid}) for _ in range(2)]
    barrier = Barrier(2)
    venue.update_leverage.return_value = {"status": "ok"}

    def send(index: int) -> str:
        barrier.wait(timeout=5)
        try:
            return hl.set_leverage("BTC", 1, testnet=False, entry_bound=bounds[index])[
                "status"
            ]
        except risk.SubmissionPending:
            return "duplicate"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(send, [0, 1])) == ["duplicate", "ok"]
    venue.update_leverage.assert_called_once()
    with get_db() as conn:
        owner = conn.execute(
            "SELECT attempt FROM portfolio_strict_preflights WHERE trade_id=?", (tid,)
        ).fetchone()[0]
        snapshot = book.read(conn)
    assert (
        snapshot["budget"]["reserved_usd"] == "7"
        and snapshot["budget"]["gross_usd"] == "102"
    )
    assert not snapshot["available"] and snapshot["budget"]["remaining_usd"] is None
    assert snapshot["legs"][0]["pending"]
    loser = next(item for item in bounds if item.attempt != owner)
    assert not definitive_open_refusal(
        hl.market_order(
            "BTC",
            "long",
            1,
            95,
            testnet=False,
            entry_bound=loser,
            idempotency_key=f"{tid}:open",
        )
    )
    venue.bulk_orders.assert_not_called()


@pytest.mark.parametrize(
    "field",
    ["worst_price", "upper_price", "netted", "take_profit", "expires_at", "decimals"],
)
def test_forged_price_or_routing_cannot_authorize_first_side_effect(
    venue: Mock, field: str
) -> None:
    from decimal import Decimal

    bound = hl.strict_bound(**{**_terms(), "trade_id": _registered()})
    altered = replace(
        bound,
        **{
            field: {
                "worst_price": Decimal("101"),
                "upper_price": Decimal("999"),
                "netted": True,
                "take_profit": Decimal(110),
                "expires_at": float("inf"),
                "decimals": 5,
            }[field]
        },
    )
    response = hl.set_leverage("BTC", 1, testnet=False, entry_bound=altered)
    assert response.get("error")
    venue.update_leverage.assert_not_called()


def test_no_retry_on_timeout_containing_429_and_no_reclaim_before_leverage(
    venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = _registered()
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    venue.update_leverage.return_value = {"status": "ok"}
    venue.bulk_orders.side_effect = TimeoutError("lost response for order 74298")
    with pytest.raises(TimeoutError):
        scanner._execute_direct("open", tid, "S1", "BTC", "long", 1, 100, stop_loss=95)
    with pytest.raises(risk.SubmissionPending):
        scanner._execute_direct("open", tid, "S1", "BTC", "long", 1, 100, stop_loss=95)
    venue.update_leverage.assert_called_once()
    venue.bulk_orders.assert_called_once()
    with get_db() as conn:
        assert (
            conn.execute("SELECT status FROM trades WHERE id=?", (tid,)).fetchone()[0]
            == "OPEN"
        )


@pytest.mark.parametrize(
    "changed", ["stop", "settings", "order_type", "client_id", None]
)
def test_positive_429_rechecks_the_sealed_payload_and_risk_before_retry(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, changed: str | None
) -> None:
    from forven.db import kv_set

    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    venue.update_leverage.return_value = {"status": "ok"}
    assert hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["status"] == "ok"
    monkeypatch.setattr(hl, "_HL_RATELIMIT_BASE_BACKOFF_SECONDS", 0)

    class Limited(Exception):
        status_code = 429

    def call(orders: list[dict]) -> dict:
        if venue.bulk_orders.call_count == 1:
            if changed == "stop":
                orders[1]["order_type"]["trigger"]["triggerPx"] = 90
            if changed == "order_type":
                orders[1]["reduce_only"] = False
            if changed == "client_id":
                orders[0]["cloid"] = "other"
            if changed == "settings":
                kv_set("daemon_state", {})
            raise Limited()
        return venue.bulk_orders.return_value

    venue.bulk_orders.side_effect = call
    result = hl.market_order(
        "BTC",
        "long",
        1,
        95,
        testnet=False,
        entry_bound=bound,
        idempotency_key=f"{tid}:open",
    )
    if changed:
        assert definitive_open_refusal(result)
        venue.bulk_orders.assert_called_once()
    else:
        assert result["filled_size"] == 1
        assert venue.bulk_orders.call_count == 2
        assert result["portfolio_execution"]["attempts"] == 2
    with get_db() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM portfolio_strict_submissions"
            ).fetchone()[0]
            == 1
        )


def test_transaction_rechecks_book_changes_during_gate_evaluation(
    venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    original = risk.check_live_portfolio_budget

    def changed(*args: object, **kwargs: object) -> tuple[bool, str]:
        result = original(*args, **kwargs)
        with get_db() as conn:
            _insert_open(conn, "competing", "BTC", "long", 100, 1, 95)
        return result

    monkeypatch.setattr(risk, "check_live_portfolio_budget", changed)
    response = hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)
    assert "book_changed" in response["error"]
    venue.update_leverage.assert_not_called()


def test_duplicate_event_cannot_be_repackaged_as_a_new_trade(venue: Mock) -> None:
    tid = _registered()
    venue.update_leverage.return_value = {"status": "ok"}
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    assert hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["status"] == "ok"
    # A local veto after leverage legitimately failed the first trade. Even
    # after its slot clears, a rescan is still the same business event.
    risk.confirm_entry_refusal(bound)
    scanner._fail_unfilled_open_trade(tid, "expired")
    with get_db() as conn:
        assert (
            conn.execute("SELECT status FROM trades WHERE id=?", (tid,)).fetchone()[0]
            == "FAILED"
        )
    other = _registered(
        portfolio_signal_bar="2026-10-02 08:00:00-04:00", portfolio_timeframe="4H"
    )
    retry = hl.strict_bound(**{**_terms(), "trade_id": other})
    with pytest.raises(ValueError, match="entry_event_already_claimed"):
        risk.recheck_entry(retry, f"{other}:open")
    denied = hl.set_leverage("BTC", 1, testnet=False, entry_bound=retry)
    assert "entry_event_already_claimed" in denied["error"]
    with get_db() as conn:
        assert not conn.execute(
            "SELECT 1 FROM portfolio_strict_preflights WHERE trade_id=?", (other,)
        ).fetchone()
    venue.update_leverage.assert_called_once()
    venue.bulk_orders.assert_not_called()


@pytest.mark.parametrize("bar", [None, "", "not-a-bar"])
def test_ambiguous_signal_cannot_claim_leverage(venue: Mock, bar: object) -> None:
    tid = _registered(portfolio_signal_bar=bar)
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    assert (
        "signal_bar_missing"
        in hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["error"]
    )
    venue.update_leverage.assert_not_called()


def test_late_failure_from_other_caller_cannot_release_earlier_send(
    venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    tid = _registered()
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    venue.update_leverage.return_value = {"status": "ok"}
    venue.bulk_orders.side_effect = TimeoutError("unknown")
    with pytest.raises(TimeoutError):
        scanner._execute_direct("open", tid, "S1", "BTC", "long", 1, 100, stop_loss=95)
    monkeypatch.setattr(risk, "is_trading_allowed", lambda: (False, "halted"))
    with pytest.raises(risk.SubmissionPending):
        scanner._execute_direct("open", tid, "S1", "BTC", "long", 1, 100, stop_loss=95)
    wrong = hl.strict_bound(**{**_terms(), "trade_id": tid})
    risk.confirm_entry_refusal(wrong, venue_rejected=True)
    scanner._fail_unfilled_open_trade(tid, "late refusal on another thread")
    with get_db() as conn:
        row = conn.execute(
            "SELECT t.status,e.refused_ms FROM trades t JOIN portfolio_positions p ON t.id=p.trade_id JOIN portfolio_strict_intents e ON t.id=e.trade_id WHERE t.id=?",
            (tid,),
        ).fetchone()
        assert tuple(row) == ("OPEN", None)
    venue.update_leverage.assert_called_once()
    venue.bulk_orders.assert_called_once()


@pytest.mark.parametrize(
    "setting", ["system_paused", "forven:live:asset_ceilings", "probation"]
)
def test_preflight_sees_authority_changes_in_risk_window(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    from forven.db import kv_set

    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    original = risk.check_live_portfolio_budget

    def changed(*args: object, **kwargs: object) -> tuple[bool, str]:
        result = original(*args, **kwargs)
        if setting == "probation":
            with get_db() as conn:
                conn.execute("UPDATE strategies SET stage='paper' WHERE id='S1'")
        else:
            kv_set(setting, True if setting == "system_paused" else {"S1": 1})
        return result

    monkeypatch.setattr(risk, "check_live_portfolio_budget", changed)
    assert (
        "book_changed"
        in hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["error"]
    )
    venue.update_leverage.assert_not_called()


@pytest.mark.parametrize("side,stop", [("long", 98), ("short", 102)])
def test_sizing_fits_in_budget_at_the_approved_price_before_registering(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, side: str, stop: float
) -> None:
    from forven.api_domains import paper_control as pc

    # A $1.01 maximum, $2 mid-to-stop and $2 IOC allowance permit .252 BTC
    # at this venue step. A mid-only calculation would ask for .505 BTC.
    monkeypatch.setattr(risk, "get_live_notional_ceilings", lambda: {})
    opts = dict(
        venue_url=hl.constants.MAINNET_API_URL,
        sid="S1",
        side=side,
        stop=stop,
        risk_budget_usd=1.01,
    )
    assert scanner._strict_live_size("BTC", 0.505, 2.02, 100, probation={}, **opts) == (
        0.252,
        None,
    )
    assert pc._size_manual_risk("BTC", side, 1010, 0.001, 100, stop, 1) == (
        0.252,
        "1.01",
    )
    monkeypatch.setattr(
        risk, "get_live_notional_ceilings", lambda: {"S1": {"ceiling_usd": "20.4"}}
    )
    assert scanner._strict_live_size("BTC", 0.505, 2.02, 100, probation={}, **opts) == (
        0.2,
        None,
    )
    assert scanner._strict_live_size("BTC", 0.15, 0.6, 100, probation={}, **opts) == (
        0.15,
        None,
    )
    venue.update_leverage.assert_not_called()
    venue.bulk_orders.assert_not_called()


def test_short_minimum_uses_the_price_that_can_reach_the_order(
    venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    qty, reason = scanner._strict_live_size(
        "BTC",
        0.102,
        0.408,
        100,
        probation={},
        sid="S1",
        side="short",
        stop=102,
        risk_budget_usd=5,
        venue_url=hl.constants.MAINNET_API_URL,
    )
    assert qty is None and reason.startswith("below_minimum")
    assert "$9.996" in reason
    venue.update_leverage.assert_not_called()
    venue.bulk_orders.assert_not_called()


def test_incomplete_limits_stop_sizing_before_registration(
    venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(risk, "get_live_notional_ceilings", Mock(side_effect=OSError()))
    qty, reason = scanner._strict_live_size(
        "BTC",
        0.3,
        1.2,
        100,
        probation={},
        sid="S1",
        side="short",
        stop=102,
        risk_budget_usd=5,
        venue_url=hl.constants.MAINNET_API_URL,
    )
    assert qty is None and reason.startswith("bounds_unavailable")
    venue.update_leverage.assert_not_called()
    venue.bulk_orders.assert_not_called()


@pytest.mark.parametrize(
    "price,qty,extra,issue",
    [
        (100, 1, {}, None),
        (100, 0.4, {}, None),
        (100, 0.4, {"filled_size": 1}, None),
        (102.01, 1, {}, "fill_outside_limit"),
        (95, 1, {}, "fill_beyond_stop"),
        (100, 1.1, {}, "fill_exceeds_order"),
        (100, 0.2, {"filled_size": 1.1}, "fill_exceeds_order"),
        (100, 1, {"stop_loss_price": 92}, "stop_risk_exceeded"),
        (100, 1, {"exchange_stop_order_id": None}, "protection_unknown"),
        (100, 1, {"protective_stop_unarmed": True}, "protection_unknown"),
        (100, 1, {"manual_pause": True}, "protection_unknown"),
    ],
)
def test_after_fill_additions_and_operator_view_agree(
    venue: Mock,
    price: float,
    qty: float,
    extra: dict,
    issue: str | None,
) -> None:
    import json
    from forven.db import get_db_best_effort
    from forven.portfolio import guards, book

    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    venue.update_leverage.return_value = {"status": "ok"}
    hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)
    venue.bulk_orders.return_value["response"]["data"]["statuses"][0]["filled"].update(
        avgPx=str(price), totalSz=str(extra.get("filled_size", qty))
    )
    result = hl.market_order(
        "BTC",
        "long",
        1,
        95,
        testnet=False,
        entry_bound=bound,
        idempotency_key=f"{tid}:open",
    )
    assert result["entry_price"] == price
    assert scanner._persist_live_entry_fill(
        tid,
        price,
        signal_price=100,
        exchange_order_id="11",
        filled_size=qty,
        mark_price=100,
    )
    with get_db() as conn:
        data = json.loads(
            conn.execute(
                "SELECT signal_data FROM trades WHERE id=?", (tid,)
            ).fetchone()[0]
        )
        data.update({"exchange_stop_order_id": "12", **extra})
        conn.execute(
            "UPDATE trades SET signal_data=? WHERE id=?", (json.dumps(data), tid)
        )
        snap = book.read(conn)
        (leg,) = snap["legs"]
        assert leg["issue"] == issue and leg["trade_id"] == tid
        assert not leg["pending"] and float(leg["units"]) == qty
        assert snap["available"] == (issue is None)
        if issue:
            assert issue in snap["reasons"]
            assert (
                snap["entry_permission"] == "held" and snap["exit_health"] == "review"
            )
            assert snap["budget"]["remaining_usd"] is None
    assert guards.entry_hold(get_db_best_effort) == issue
    assert venue.bulk_orders.call_count == 1


@pytest.mark.parametrize(
    "price,issue",
    [(100, None), (97.99, "fill_outside_limit"), (102.1, "valuation_exceeded")],
)
def test_short_fill_requires_minimum_and_valuation_limit(
    price: float, issue: str | None
) -> None:
    from forven.portfolio.protection import fill_issue

    row = dict(
        direction="short",
        asset="SOL",
        size=2,
        fill_entry_price=price,
        claimed_units=2,
        claimed_stop=105,
        claimed_upper=102,
        claimed_worst=98,
        claimed_risk=14,
        submitted_asset="SOL",
        submitted_side="short",
        submitted_limit=98,
        submitted_units=2,
        submitted_stop=105,
        leverage_confirmed_ms=1000,
    )
    data = dict(exchange_stop_order_id="14", stop_loss_price=105)
    assert fill_issue(row, data) == issue
    for changes in (
        {"submitted_asset": "ETH"},
        {"refused_ms": 1001},
        {"submitted_units": None},
        {"submitted_side": "long"},
        {"submitted_limit": 97.5},
    ):
        assert fill_issue({**row, **changes}, data) == "submission_unmatched"


def test_bot_intent_reaches_fake_sdk_and_preserves_actual_fill(
    armed: tuple[dict, Mock],
    venue: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time
    from forven.db import get_db_best_effort
    from forven.portfolio import guards, book

    bot, send = armed
    send.side_effect = _execute_direct
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    monkeypatch.setattr("forven.live_netting.active_for", lambda vault: False)
    monkeypatch.setattr(risk, "check_live_strategy_ceiling", _real_ceiling)
    monkeypatch.setattr(risk, "check_live_portfolio_budget", _real_budget)
    venue.update_leverage.return_value = {"status": "ok"}
    venue.bulk_orders.return_value["response"]["data"]["statuses"][0]["filled"][
        "totalSz"
    ] = "0.4"
    position, message = attempt_bot(
        bot,
        qty=0.55,
        request_id="bot-approval-1",
        requested_ms=time.time_ns() // 1_000_000,
    )
    assert position, message
    assert position["qty"] == 0.4
    assert venue.bulk_orders.call_count == venue.update_leverage.call_count == 1
    with get_db() as conn:
        (row,) = guards.open_rows(conn)
        assert row["strategy_id"] == "bot:" + bot["id"]
        assert row["submitted_units"] == "0.55"
        assert book.read(conn)["legs"][0]["issue"] is None
    assert guards.entry_hold(get_db_best_effort) is None


@pytest.mark.parametrize(
    "statuses, rejected",
    [
        ([{"error": "Insufficient margin"}], True),
        ([{}, {"error": "stop rejected"}], False),
        (
            [{"filled": {"avgPx": "101", "totalSz": "1"}}, {"error": "stop rejected"}],
            False,
        ),
        ([{"error": "invalid", "filled": {"oid": 9, "totalSz": "1"}}], False),
        ([{"error": None}], False),
    ],
)
def test_a_protective_refusal_cannot_release_a_lost_entry_reply(
    venue: Mock,
    statuses: list[dict],
    rejected: bool,
) -> None:
    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    venue.update_leverage.return_value = {"status": "ok"}
    assert hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["status"] == "ok"
    venue.bulk_orders.return_value = {
        "status": "ok",
        "response": {"data": {"statuses": statuses}},
    }
    with pytest.raises(RuntimeError) as error:
        hl.market_order(
            "BTC",
            "long",
            1,
            95,
            testnet=False,
            entry_bound=bound,
            idempotency_key=f"{tid}:open",
        )
    assert bool(definitive_open_refusal(error.value)) == rejected
    risk.confirm_entry_refusal(bound)
    scanner._fail_unfilled_open_trade(tid, str(error.value))
    with get_db() as conn:
        status, refusal = conn.execute(
            "SELECT t.status,e.refused_ms FROM trades t JOIN portfolio_strict_intents e ON t.id=e.trade_id WHERE id=?",
            (tid,),
        ).fetchone()
        assert status == ("FAILED" if rejected else "OPEN")
        assert bool(refusal) == rejected
        assert (
            bool(
                conn.execute(
                    "SELECT 1 FROM portfolio_positions WHERE trade_id=?", (tid,)
                ).fetchone()
            )
            != rejected
        )


@pytest.mark.parametrize(
    "change",
    [
        "clean",
        "budget",
        "mark",
        "account",
        "halt",
        "position",
        "cancel_pending",
        "storage",
        "tighten_halted",
        "tighten_race",
    ],
)
def test_stop_change_charges_before_old_order_cancellation_and_keeps_old_on_races(
    venue: Mock,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    import json
    from fastapi import HTTPException
    from forven import daemon
    from forven.api_domains import paper_control as pc
    from forven.db import kv_get, kv_set
    from forven.portfolio import book

    tid = _registered()
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    monkeypatch.setattr(pc, "_live_testnet", lambda: False)
    venue.update_leverage.return_value = {"status": "ok"}
    result = scanner._execute_direct(
        "open", tid, "S1", "BTC", "long", 1, 100, stop_loss=95
    )
    assert result["filled_size"] == 1
    trade = pc._load_open_trade_row(tid)
    data = json.loads(trade["signal_data"])
    assert data.get("exchange_stop_order_id") == "12"
    calls = []
    tightening = change.startswith("tighten")
    proposed = 96 if tightening else 92
    if tightening:
        monkeypatch.setattr(risk, "is_trading_allowed", lambda: (False, "halted"))

    def place(*args: object) -> str:
        calls.append("place")
        assert pc._load_open_trade_row(tid)["signal_data"] == trade["signal_data"]
        if change == "budget":
            with get_db() as conn:
                _insert_open(conn, "T-other", "ETH", "long", 100, 1, 95)
        if change == "mark":
            state = kv_get("daemon_state")
            state["last_prices"]["BTC"] = 101
            kv_set("daemon_state", state)
        if change == "account":
            monkeypatch.setattr(daemon, "account_scope", lambda testnet: "new")
        if change == "halt":
            monkeypatch.setattr(risk, "is_trading_allowed", lambda: (False, "halted"))
        if change in ("position", "tighten_race"):
            pc._update_open_trade_signal_data(
                tid, {"stop_loss_price": 97, "exchange_stop_order_id": "14"}
            )
        if change == "storage":
            with get_db() as conn:
                conn.execute(
                    "CREATE TRIGGER bad_write BEFORE INSERT ON portfolio_stop_changes BEGIN SELECT RAISE(ABORT,'unavailable'); END"
                )
        return "13"

    def cancel(asset: str, oid: object, vault: str | None) -> bool:
        calls.append(str(oid))
        with get_db() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM portfolio_stop_changes"
            ).fetchone()[0]
            stored = json.loads(
                conn.execute(
                    "SELECT signal_data FROM trades WHERE id=?", (tid,)
                ).fetchone()[0]
            )
        if str(oid) == "12":
            assert (
                stored["stop_loss_price"] == proposed
                and stored["exchange_stop_order_id"] == "13"
            )
            assert stored["protective_cancel_pending_order_ids"] == ["12"]
            assert count == int(not tightening)
        else:
            assert stored["exchange_stop_order_id"] in ("12", "14") and count == 0
        return change != "cancel_pending"

    monkeypatch.setattr(pc, "_place_live_protective", place)
    monkeypatch.setattr(pc, "_cancel_live_order", cancel)
    if change in ("clean", "cancel_pending", "tighten_halted"):
        pc._apply_levels_to_open_trade(trade, {"stop_loss": proposed})
        assert calls == ["place", "12"]
        with get_db() as conn:
            view = book.read(conn)
            assert view["legs"][0]["issue"] == (
                "protection_unknown" if change == "cancel_pending" else None
            )
            assert view["budget"]["open_usd"] == ("4" if tightening else "8")
        if change == "clean":
            with get_db() as conn:
                authorization = conn.execute(
                    "SELECT stop,risk_usd,previous_stop FROM portfolio_stop_changes"
                ).fetchone()
                assert tuple(authorization) == ("92", "8", "95")
    else:
        with pytest.raises(HTTPException, match="Stop unchanged"):
            pc._apply_levels_to_open_trade(trade, {"stop_loss": proposed})
        assert calls == (["place"] if change == "account" else ["place", "13"])
        with get_db() as conn:
            assert not conn.execute("SELECT * FROM portfolio_stop_changes").fetchall()
    status = json.loads(pc._load_open_trade_row(tid)["signal_data"])
    if change in ("account", "cancel_pending"):
        assert status["protective_cancel_pending_order_ids"] == (
            ["13"] if change == "account" else ["12"]
        )
    else:
        assert not status.get("protective_cancel_pending_order_ids")


@pytest.mark.parametrize(
    "condition",
    [
        "stale",
        "missing",
        "future",
        "nonfinite",
        "crossed",
        "unsorted",
        "truncated",
        "unexpected_coin",
        "bad_size",
        "adverse",
        "stop",
        "stale_at_signing",
    ],
)
def test_require_fresh_actionable_l2_at_submission(
    venue: Mock,
    monkeypatch: pytest.MonkeyPatch,
    condition: str,
) -> None:
    import time
    from forven.exchange import liquidity
    from forven.portfolio import execution

    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    venue.update_leverage.return_value = {"status": "ok"}
    assert hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["status"] == "ok"
    now = time.time_ns() // 1_000_000
    response = {
        "coin": "BTC",
        "time": now,
        "levels": [[{"px": "99.99", "sz": 100}], [{"px": "100.01", "sz": 100}]],
    }
    bid, ask = response["levels"]
    if condition == "stale":
        response["time"] = now - 5000
    if condition == "missing":
        response.pop("time")
    if condition == "future":
        response["time"] = now + 3000
    if condition == "nonfinite":
        ask[0]["sz"] = "inf"
    if condition == "crossed":
        ask[0]["px"] = "99.98"
    if condition == "unsorted":
        bid.append({"px": 100, "sz": 200})
    if condition == "truncated":
        bid.append({"px": "invalid"})
    if condition == "unexpected_coin":
        response["coin"] = "ETH"
    if condition == "bad_size":
        bid[0]["sz"] = True
    if condition == "adverse":
        bid[0]["px"], ask[0]["px"] = 102, 102.01
    if condition == "stop":
        bid[0]["px"], ask[0]["px"] = 94.99, 95.01
    if condition == "stale_at_signing":
        original = risk.recheck_entry

        def delayed(*args: object, **kwargs: object) -> None:
            original(*args, **kwargs)
            monkeypatch.setattr(execution, "MAX_BOOK_AGE_MS", 0)

        monkeypatch.setattr(risk, "recheck_entry", delayed)
    monkeypatch.setattr(liquidity, "_post_info", lambda query: response)
    result = hl.market_order(
        "BTC",
        "long",
        1,
        95,
        testnet=False,
        entry_bound=bound,
        idempotency_key=f"{tid}:open",
    )
    assert definitive_open_refusal(result)
    venue.bulk_orders.assert_not_called()
    with get_db() as conn:
        claim = conn.execute(
            "SELECT * FROM portfolio_strict_submissions WHERE trade_id=?", (tid,)
        ).fetchone()
        assert bool(claim) == (condition == "stale_at_signing")


@pytest.mark.parametrize("replacement", ["fresh", "stale", "missing", "adverse"])
def test_signer_wait_requires_a_new_book_before_submission(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, replacement: str,
) -> None:
    """A 2,001 ms wait may refresh the quote outside the lock, never extend it."""
    from forven.exchange import liquidity

    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    venue.update_leverage.return_value = {"status": "ok"}
    assert hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["status"] == "ok"
    quote_clock = _pin_quote_clock(monkeypatch)
    monkeypatch.setattr(risk, "time", quote_clock)
    read = liquidity._post_info
    books: list[int] = []
    held = False
    waited = False

    class DelayedSigner:
        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            nonlocal held, waited
            assert not held
            if not waited:
                if not blocking:
                    return False
                quote_clock.time_ns.return_value += 2_001_000_000
                quote_clock.monotonic_ns.return_value += 2_001_000_000
                waited = True
            held = True
            return True

        def release(self) -> None:
            nonlocal held
            assert held
            held = False

    def book(query: dict) -> dict:
        assert not held
        data = read(query)
        books.append(data["time"])
        if waited:
            if replacement == "stale":
                data["time"] = books[0]
            elif replacement == "missing":
                data.pop("time")
            elif replacement == "adverse":
                data["levels"][0][0]["px"], data["levels"][1][0]["px"] = "102", "102.01"
        return data

    monkeypatch.setattr(hl, "_HL_SUBMIT_LOCK", DelayedSigner())
    monkeypatch.setattr(liquidity, "_post_info", book)
    result = hl.market_order(
        "BTC", "long", 1, 95, testnet=False, entry_bound=bound, idempotency_key=f"{tid}:open",
    )
    assert waited and not held
    assert len(books) == 2 and books[1] - books[0] == 2_001
    if replacement == "fresh":
        assert result["status"] == "ok"
        venue.bulk_orders.assert_called_once()
        with get_db() as conn:
            assert conn.execute(
                "SELECT received_ms FROM portfolio_strict_acknowledgements WHERE trade_id=?", (tid,)
            ).fetchone()[0] == books[1]
    else:
        assert definitive_open_refusal(result)
        venue.bulk_orders.assert_not_called()


def _ack_before_trade_write(
    venue: Mock, *, quantity: str = "0.4"
) -> tuple[str, entry_guard.EntryBound]:
    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    venue.update_leverage.return_value = {"status": "ok"}
    assert hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["status"] == "ok"
    venue.bulk_orders.return_value["response"]["data"]["statuses"][0]["filled"][
        "totalSz"
    ] = quantity
    # This fixture starts with an acknowledged order. Keep the fake book,
    # signer and receipt on one market tick even under a busy test runner.
    # test_require_fresh_actionable_l2_at_submission covers actual expiry.
    with pytest.MonkeyPatch.context() as clock_patch:
        clock_patch.setattr(risk, "time", _pin_quote_clock(clock_patch))
        result = hl.market_order(
            "BTC",
            "long",
            1,
            95,
            testnet=False,
            entry_bound=bound,
            idempotency_key=f"{tid}:open",
        )
    assert result.get("entry_price") == 100, result.get("error")
    with get_db() as conn:
        proof = conn.execute(
            "SELECT * FROM portfolio_strict_acknowledgements WHERE trade_id=?", (tid,)
        ).fetchone()
        assert (proof["venue_id"], proof["stop_id"], proof["units"]) == (
            "11",
            "12",
            quantity,
        )
        assert "local" not in proof["evidence"]
        assert not conn.execute(
            "SELECT fill_entry_price FROM trades WHERE id=?", (tid,)
        ).fetchone()[0]
    return tid, bound


@pytest.mark.parametrize(
    "change",
    [
        "match",
        "wrong_wallet",
        "wrong_route",
        "wrong_side",
        "price",
        "units",
        "duplicate",
        "flat",
        "working",
        "lost",
        "late_id",
        "close_pending",
        "nested_exit",
        "emergency",
        "overfill",
        "no_stop",
    ],
)
def test_restart_only_recovers_acknowledgements_with_a_matching_position(
    venue: Mock,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    from forven import daemon
    from forven.db import get_db_best_effort
    from forven.portfolio import book, guards
    from forven.api_domains.paper_control import _update_open_trade_signal_data

    tid, _ = _ack_before_trade_write(
        venue, quantity="1.4" if change == "overfill" else "0.4"
    )
    if change == "wrong_wallet":
        monkeypatch.setattr(daemon, "account_scope", lambda testnet: "other")
    if change == "wrong_route":
        monkeypatch.setattr(hl, "_configured_main_wallet", lambda: "other")
    if change == "lost":
        with get_db() as conn:
            conn.execute(
                "DELETE FROM portfolio_strict_acknowledgements WHERE trade_id=?", (tid,)
            )
    if change == "late_id":
        _update_open_trade_signal_data(tid, {"entry_exchange_order_id": "123"})
    if change == "close_pending":
        _update_open_trade_signal_data(tid, {"pending_close_reconcile": True})
    if change == "nested_exit":
        _update_open_trade_signal_data(tid, {"pending_maker_close": {"phase": "maker"}})
    if change == "emergency":
        _update_open_trade_signal_data(tid, {"pending_close_reason": "kill_switch"})
    pos = {
        "asset": "BTC",
        "direction": "short" if change == "wrong_side" else "long",
        "size": 0.5 if change == "units" else 1.4 if change == "overfill" else 0.4,
        "entry_price": 99 if change == "price" else 100,
    }
    response = {
        "positions": []
        if change == "flat"
        else [pos, pos]
        if change == "duplicate"
        else [pos],
        "open_orders": []
        if change == "no_stop"
        else [{"coin": "BTC", "oid": 11 if change == "working" else 12}],
    }
    risk.sync_from_trades()
    ok = change in ("match", "no_stop")
    assert risk._restore_matched_receipts(response, None, False) == (
        [tid] if ok else []
    )
    assert risk._restore_matched_receipts(response, None, False) == []
    with get_db() as conn:
        current = dict(
            conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone()
        )
        snapshot = book.read(conn)
    assert current["status"] == "OPEN"
    (leg,) = snapshot["legs"]
    if ok:
        assert current["size"] == 0.4 and current["fill_entry_price"] == 100
        assert leg["reported_units"] == "0.4" and leg["submitted_units"] == "1"
        assert (
            snapshot["budget"]["reserved_usd"] == "0"
            and snapshot["budget"]["open_usd"] == "2"
        )
        assert guards.entry_hold(get_db_best_effort) == (
            "protection_unknown" if change == "no_stop" else None
        )
    else:
        assert not current["fill_entry_price"] and guards.entry_hold(get_db_best_effort)
        assert snapshot["budget"]["remaining_usd"] is None and snapshot["budget"][
            "reserved_usd"
        ] == ("9.8" if change == "overfill" else "7")
        if change == "overfill":
            assert leg["issue"] == "fill_exceeds_order"
            assert snapshot["budget"]["gross_usd"] == "142.8"
            (charged,) = risk.live_portfolio_exposure()["positions"]
            assert charged["risk_usd"] == 9.8
            assert charged["notional_usd"] == 142.8
    venue.bulk_orders.assert_called_once()


@pytest.mark.parametrize("flat", [False, True])
def test_unanswered_order_cannot_be_ghost_closed_or_adopted_from_aggregate(
    venue: Mock,
    monkeypatch: pytest.MonkeyPatch,
    flat: bool,
) -> None:
    from forven.db import get_db_best_effort
    from forven.portfolio import guards

    tid, _ = _ack_before_trade_write(venue)
    with get_db() as conn:
        conn.execute(
            "DELETE FROM portfolio_strict_acknowledgements WHERE trade_id=?", (tid,)
        )
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)
    monkeypatch.setattr(
        hl,
        "get_positions",
        lambda **kw: {
            "positions": []
            if flat
            else [
                {
                    "position": {
                        "coin": "BTC",
                        "szi": "0.4",
                        "entryPx": "100",
                        "leverage": {"value": 1},
                    }
                }
            ]
        },
    )
    monkeypatch.setattr(hl, "get_open_orders", lambda **kw: [])
    monkeypatch.setattr(
        hl, "place_protective_stop", lambda *a, **kw: {"stop_order_id": 12}
    )
    for _ in range(3):
        summary = risk.reconcile_exchange_positions(testnet=False)
        assert any(
            d["type"] == "entry_execution_unverified" for d in summary["discrepancies"]
        )
        assert not summary["synced"]
    with get_db() as conn:
        assert tuple(
            conn.execute(
                "SELECT status,fill_entry_price,size FROM trades WHERE id=?", (tid,)
            ).fetchone()
        ) == ("OPEN", None, 1)
        assert conn.execute(
            "SELECT 1 FROM portfolio_positions WHERE trade_id=?", (tid,)
        ).fetchone()
    assert guards.entry_hold(get_db_best_effort)
    venue.bulk_orders.assert_called_once()


def test_detached_claim_vetoes_entries_and_has_no_fictitious_capacity(
    venue: Mock,
) -> None:
    from forven.db import get_db_best_effort
    from forven.portfolio import guards, book

    tid, _ = _ack_before_trade_write(venue)
    with get_db() as conn:
        conn.execute("UPDATE trades SET status='FAILED' WHERE id=?", (tid,))
    assert guards.entry_hold(get_db_best_effort) == "unmatched_claim"
    with get_db() as conn:
        state = book.read(conn)
        assert (
            "unmatched_claim" in state["reasons"]
            and state["entry_permission"] == "held"
        )
        assert (
            state["budget"]["remaining_usd"] is None
            and state["budget"]["open_usd"] is None
        )


def test_history_is_bound_to_wallet_and_excludes_secrets(venue: Mock) -> None:
    import json
    from forven.db import kv_get, kv_set
    from forven.portfolio import read_model

    tid, bound = _ack_before_trade_write(venue)
    view = read_model.snapshot()
    (attempt,) = view["orders"]
    assert attempt["trade_id"] == tid and attempt["source"] == "scanner"
    assert attempt["state"] == "acknowledged"
    assert (
        attempt["claimed_ms"]
        <= attempt["confirmed_ms"]
        <= attempt["submitted_ms"]
        <= attempt["ack_ms"]
    )
    assert attempt["reported_units"] == "0.4" and attempt["reported_price"] == "100"
    assert attempt["submitted_units"] == "1" and attempt["reserved_usd"] == "7"
    assert (
        not {"client_id", "account_tag", "signal_data", "venue_id", "scope_id"}
        & attempt.keys()
    )
    assert not any(
        secret in json.dumps(attempt)
        for secret in (json.dumps("verified"), bound.account_tag, bound.attempt)
    )
    state = kv_get("daemon_state")
    state["exchange_account"]["account_scope"] = "another-wallet"
    kv_set("daemon_state", state)
    other = read_model.snapshot()
    assert other["scope_id"] != view["scope_id"] and other["orders"] == []
    assert (
        other["entry_permission"] == "held"
        and "order_scope_changed" in other["reasons"]
    )
    assert other["budget"]["remaining_usd"] is None


@pytest.mark.parametrize(
    "change", ["match", "not_shared", "different_wallet", "unresolved_carry", "working"]
)
def test_recovery_on_shared_wallet_requires_signed_position_and_protection(
    venue: Mock,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    import json
    import time
    from forven import live_netting
    from forven.db import kv_get, kv_set, get_db_best_effort
    from forven.portfolio import book, guards

    state = kv_get("daemon_state")
    state["last_mark_check_at"] = time.time()
    kv_set("daemon_state", state)
    monkeypatch.setattr(live_netting, "active_for", lambda vault: vault is None)
    monkeypatch.setattr(live_netting, "coin_block_reason", lambda asset: None)
    monkeypatch.setattr(live_netting, "coin_leverage", lambda asset: 0)
    monkeypatch.setattr(
        live_netting, "slot_state", lambda *a, **kw: {"weights": {}, "slots": 25}
    )
    monkeypatch.setattr(live_netting, "_stop_account", lambda testnet: "account")
    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid, "netted": True})
    venue.update_leverage.return_value = {"status": "ok"}
    assert hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["status"] == "ok"
    venue.bulk_orders.return_value["response"]["data"]["statuses"] = [
        {"filled": {"oid": 11, "avgPx": "100", "totalSz": "0.4"}}
    ]
    result = hl.market_order(
        "BTC",
        "long",
        1,
        testnet=False,
        entry_bound=bound,
        idempotency_key=f"{tid}:open",
    )
    assert result["entry_price"] == 100
    if change == "different_wallet":
        monkeypatch.setattr(hl, "_configured_main_wallet", lambda: "other")
    if change == "unresolved_carry":
        with get_db() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS live_netting_carry_pending(coin TEXT PRIMARY KEY,started_at REAL)"
            )
            conn.execute(
                "INSERT INTO live_netting_carry_pending(coin,started_at) VALUES ('BTC',?)",
                (time.time(),),
            )
    response = {
        "positions": [
            {"asset": "BTC", "direction": "long", "size": 0.4, "entry_price": 100}
        ],
        "open_orders": [{"coin": "BTC", "oid": 11}] if change == "working" else [],
    }
    ok = change == "match"
    assert risk._restore_matched_receipts(response, None, change != "not_shared") == (
        [tid] if ok else []
    )
    with get_db() as conn:
        trade = dict(conn.execute("SELECT * FROM trades WHERE id=?", (tid,)).fetchone())
        view = book.read(conn)
    assert not view["available"] and view["entry_permission"] == "held"
    assert guards.entry_hold(get_db_best_effort)
    if ok:
        sd = json.loads(trade["signal_data"])
        assert sd["netting"] is True and sd["netting_account"] == "account"
        assert trade["size"] == 0.4 and trade["fill_entry_price"] == 100
        assert (
            view["budget"]["open_usd"] == "2" and view["budget"]["reserved_usd"] == "0"
        )
    else:
        assert not trade["fill_entry_price"] and view["budget"]["reserved_usd"] == "7"
    venue.bulk_orders.assert_called_once()


@pytest.mark.parametrize(
    "field,value",
    [
        ("reported_price", "100.1"),
        ("reported_units", "0.3"),
        ("shared_order", 1),
        ("confirmed_order_id", "22"),
    ],
)
def test_broker_report_must_match_original_fill_even_after_a_reduction(
    field: str, value: object
) -> None:
    from forven.portfolio.protection import fill_issue

    row = dict(
        direction="long",
        asset="BTC",
        size=0.1,
        fill_entry_price=100,
        claimed_units=1,
        claimed_stop=95,
        claimed_upper=102,
        claimed_worst=102,
        claimed_risk=7,
        submitted_asset="BTC",
        submitted_side="long",
        submitted_limit=102,
        submitted_units=1,
        submitted_stop=95,
        leverage_confirmed_ms=1000,
        acknowledged_ms=2000,
        reported_units="0.4",
        reported_price="100",
        shared_order=0,
        confirmed_order_id="11",
    )
    sd = {
        "entry_exchange_order_id": "11",
        "filled_size": 0.4,
        "exchange_stop_order_id": "12",
        "stop_loss_price": 95,
    }
    assert fill_issue(row, sd) is None
    assert fill_issue({**row, field: value}, sd) == "submission_unmatched"


@pytest.mark.parametrize(
    "race", ["wallet", "network", "routing", "changed_during_read", "fill_race"]
)
def test_reconciliation_cannot_apply_a_stale_wallet_snapshot(
    venue: Mock,
    monkeypatch: pytest.MonkeyPatch,
    race: str,
) -> None:
    from forven import daemon

    tid, _ = _ack_before_trade_write(venue)
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)

    def positions(**kw: object) -> dict:
        if race == "changed_during_read":
            monkeypatch.setattr(daemon, "account_scope", lambda testnet: "other")
        if race == "fill_race":
            assert scanner._persist_live_entry_fill(
                tid,
                100,
                signal_price=100,
                exchange_order_id="11",
                filled_size=0.4,
                mark_price=100,
            )
        return {"positions": []}

    monkeypatch.setattr(hl, "get_positions", positions)
    monkeypatch.setattr(hl, "get_open_orders", lambda **kw: [])
    cancel = Mock()
    monkeypatch.setattr(hl, "cancel_order", cancel)
    if race == "wallet":
        monkeypatch.setattr(hl, "_configured_main_wallet", lambda: "new")
    if race == "routing":
        monkeypatch.setattr(risk, "_live_netting_on", lambda: True)
    for _ in range(3 if race in {"network", "wallet", "routing"} else 1):
        result = risk.reconcile_exchange_positions(testnet=race == "network")
        assert result.get("error_kind") == "fetch_unavailable" and not result.get(
            "synced"
        )
    with get_db() as conn:
        assert (
            conn.execute("SELECT status FROM trades WHERE id=?", (tid,)).fetchone()[0]
            == "OPEN"
        )
        assert conn.execute(
            "SELECT 1 FROM portfolio_positions WHERE trade_id=?", (tid,)
        ).fetchone()
    cancel.assert_not_called()
    venue.bulk_orders.assert_called_once()


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"side": "B"},
        {"triggerPx": 97},
        {"sz": "0.3"},
        {"oid": 13},
        {"reduceOnly": False},
        {"isTrigger": "false"},
        {"tpsl": "tp"},
    ],
)
def test_first_verified_stop_time_cannot_be_backfilled_from_the_bracket_ack(
    venue: Mock,
    monkeypatch: pytest.MonkeyPatch,
    bad: dict,
) -> None:
    from forven.portfolio import read_model

    tid, _ = _ack_before_trade_write(venue)
    before = read_model.snapshot()["orders"][0]
    assert (
        before["stop_ack_ms"] == before["ack_ms"]
        and before["protection_verified_ms"] is None
    )
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)
    monkeypatch.setattr(
        hl,
        "get_positions",
        lambda **kw: {
            "positions": [
                {
                    "position": {
                        "coin": "BTC",
                        "szi": "0.4",
                        "leverage": {"value": 1},
                        "entryPx": 100,
                    }
                }
            ]
        },
    )
    resting = {
        "coin": "BTC",
        "oid": 12,
        "side": "A",
        "sz": "0.4",
        "triggerPx": "95",
        "reduceOnly": True,
        "tpsl": "sl",
        **bad,
    }
    monkeypatch.setattr(hl, "get_open_orders", lambda **kw: [resting])
    monkeypatch.setattr(
        hl,
        "place_protective_stop",
        lambda *a, **kw: {"status": "ok", "stop_order_id": "999"},
    )
    risk.reconcile_exchange_positions(testnet=False)
    (current,) = read_model.snapshot()["orders"]
    assert current["trade_id"] == tid and current["state"] == "open"
    if bad:
        assert current["protection_verified_ms"] is None
    else:
        assert current["ack_ms"] <= current["protection_verified_ms"]
        assert current["protection_kind"] == "bracket_stop"
        risk.reconcile_exchange_positions(testnet=False)
        assert (
            read_model.snapshot()["orders"][0]["protection_verified_ms"]
            == current["protection_verified_ms"]
        )


def test_independent_exit_reports_do_not_mix_sides_or_infer_a_fee(venue: Mock) -> None:
    from forven.db import get_db_best_effort
    from forven.portfolio import read_model, timeline

    tid, _ = _ack_before_trade_write(venue)
    stamp = read_model.snapshot()["orders"][0]["ack_ms"]

    def quote(px: float) -> dict:
        return dict(
            at_ms=stamp,
            received_ms=stamp,
            bid=str(px - 1),
            ask=str(px + 1),
            bid_units="8",
            ask_units="8",
        )

    start = dict(exit_requested_ms=stamp, decision_quote=quote(100))
    payload = {
        "portfolio_execution": {
            "arrival_quote": quote(99),
            "submitted_ms": stamp,
            "ack_ms": stamp + 1,
            "fill_price": "98",
            "filled_units": "0.1",
            "private": "n/a",
        }
    }
    for _ in range(2):
        result = timeline.exit_report(
            get_db_best_effort, tid, start, payload, "partial", 0.4
        )
        assert "private" not in result
    with get_db() as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM portfolio_events WHERE kind='exit_report'"
            ).fetchone()[0]
            == 1
        )
    (recent,) = read_model.snapshot()["orders"]
    assert recent["last_exit"]["outcome"] == "partial"
    assert recent["last_exit"]["filled_units"] == "0.1"
    report = timeline.exit_details(
        {"outcome": "partial", "execution": result}, "long", include_quotes=True
    )
    assert [stage["stage"] for stage in report["quotes"]["stages"]] == [
        "decision",
        "arrival",
    ]
    assert (
        report["quotes"]["costs"]["delay_usd"]
        == report["quotes"]["costs"]["fill_usd"]
        == "0.1"
    )
    assert report["quotes"]["costs"]["shortfall_usd"] is None
    for state in ("unknown", "carry_or_estimate"):
        unverified = timeline.exit_details(
            {"outcome": state, "execution": result}, "long", include_quotes=True
        )
        assert unverified["filled_units"] is None and "quotes" not in unverified


def test_failed_exit_evidence_never_suppresses_an_urgent_close(
    venue: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.portfolio import timeline

    tid, _ = _ack_before_trade_write(venue)
    assert scanner._persist_live_entry_fill(
        tid,
        100,
        signal_price=100,
        exchange_order_id="11",
        filled_size=0.4,
        mark_price=100,
    )
    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: False)
    monkeypatch.setattr(hl, "get_positions", lambda **kw: {"positions": []})
    close = Mock(
        return_value={
            "exit_price": 99,
            "filled_size": 0.4,
            "requested_size": 0.4,
            "order_id": "45",
        }
    )
    monkeypatch.setattr(hl, "close_position", close)
    monkeypatch.setattr(timeline, "event", Mock(side_effect=RuntimeError("disk")))
    result = _execute_direct("close", tid, "S1", "BTC", "long", 0.4, 99)
    assert result["_close_reconcile_state"] == "confirmed"
    assert timeline.event.call_count == 1
    close.assert_called_once()


@pytest.mark.parametrize("proof", ["receipt", "trade"])
def test_late_rejection_cannot_override_an_ack_or_a_fill(
    venue: Mock, proof: str
) -> None:
    tid, bound = _ack_before_trade_write(venue)
    with get_db() as conn:
        if proof == "trade":
            conn.execute("UPDATE trades SET fill_entry_price=100 WHERE id=?", (tid,))
            conn.execute(
                "DELETE FROM portfolio_strict_acknowledgements WHERE trade_id=?", (tid,)
            )
        submitted = conn.execute(
            "SELECT * FROM portfolio_strict_submissions WHERE trade_id=?", (tid,)
        ).fetchone()
    if proof == "receipt":
        with pytest.raises(risk.SubmissionPending, match="already acknowledged"):
            risk.recheck_entry(
                bound,
                f"{tid}:open",
                submission=(
                    submitted["client_id"],
                    float(submitted["units"]),
                    float(submitted["price_limit"]),
                ),
                retry=True,
            )
    risk.confirm_entry_refusal(bound, venue_rejected=True)
    scanner._fail_unfilled_open_trade(tid, "late rejection")
    with get_db() as conn:
        row = conn.execute(
            "SELECT t.status,e.refused_ms FROM trades t JOIN portfolio_strict_intents e ON t.id=e.trade_id WHERE t.id=?",
            (tid,),
        ).fetchone()
        assert tuple(row) == ("OPEN", None)
    venue.bulk_orders.assert_called_once()


def test_journal_quality_uses_only_past_reports_and_correct_entry_and_exit_side(
    venue: Mock,
) -> None:
    import json
    from decimal import Decimal as D
    from forven.portfolio import quality, ledger
    from forven.portfolio.models import identity

    tid, bound = _ack_before_trade_write(venue)

    def quote(at: int, mid: int) -> dict:
        return {
            "at_ms": at - 2,
            "received_ms": at - 1,
            "bid": mid - 1,
            "ask": mid + 1,
            "bid_units": 10,
            "ask_units": 10,
        }

    proof = {
        "submitted_ms": 1100,
        "ack_ms": 1300,
        "duration_us": 200150,
        "arrival_quote": quote(1100, 99),
        "fill_price": 100,
        "filled_units": ".4",
    }
    with get_db() as conn:
        conn.execute(
            "UPDATE portfolio_strict_submissions SET submitted_ms=1050,decision_id='choice' WHERE trade_id=?",
            (tid,),
        )
        conn.execute(
            "UPDATE portfolio_strict_context SET decision_id='choice' WHERE trade_id=?",
            (tid,),
        )
        conn.execute(
            "UPDATE portfolio_strict_acknowledgements SET evidence=?,received_ms=1301 WHERE trade_id=?",
            (json.dumps(proof), tid),
        )
        conn.execute(
            "INSERT INTO portfolio_first_protection VALUES(?,'bracket',2000)", (tid,)
        )
        scope = conn.execute(
            "SELECT scope_id FROM portfolio_strict_context WHERE trade_id=?", (tid,)
        ).fetchone()[0]
        decision = {
            "decision_id": "choice",
            "trade_id": tid,
            "intent_id": "intent",
            "strategy_id": "S1",
            "asset": "BTC",
            "side": "long",
            "stage": "graduated",
            "family": "f",
            "outcome": "pending",
            "decision_ms": 1000,
            "decision_quote": quote(1000, 98),
        }
        prepared = ledger.prepare_batch(
            batch_id="live",
            snapshot_id="snapshot",
            scope=scope,
            mode="observe",
            run_id="scanner",
            revision=None,
            as_of_ms=900,
            complete=True,
            expected=1,
            received=1,
            inputs={},
            summary={},
            decisions=[decision],
        )
        ledger.write_batch(conn, prepared)
        for n, state in enumerate(
            ["filled", "carry_or_estimate", "unknown", "unfilled"]
        ):
            ledger.event(
                conn,
                scope,
                "e" + str(n),
                "exit_report",
                "choice",
                3000,
                3301,
                {
                    "execution": {
                        **proof,
                        "exit_requested_ms": 3000,
                        "submitted_ms": 3100,
                        "ack_ms": 3300,
                        "decision_quote": quote(3000, 98),
                        "arrival_quote": quote(3100, 99),
                    },
                    "outcome": state,
                    "requested_units": ".4",
                },
            )
        early = quality.measure(conn, 1050, 1301)["entry"]
        assert early["reports"] == early["unknown"] == 1 and early["fill_usd"] is None
        assert quality.measure(conn, 1051, 4000)["entry"]["reports"] == 0
        assert quality.measure(conn, 1000, 2000)["entry"]["p95_protection_ms"] is None
        result = quality.measure(conn, 1000, 3400)
        assert quality.measure(conn, 1000, 3301)["exit"]["reports"] == 0
        first, last = result["entry"], result["exit"]
        assert (
            first["fills"]
            == first["partials"]
            == first["arrival_samples"]
            == first["paired_samples"]
            == 1
        )
        assert (
            first["fill_usd"] == first["delay_usd"] == "0.4"
            and first["covered_usd"] == "40"
        )
        assert D(first["fill_bps"]).quantize(D(".01")) == D("101.01")
        assert first["median_response_ms"] == first["p95_response_ms"] == "200.15"
        assert first["p95_protection_ms"] == "700"
        assert (last["reports"], last["unknown"], last["declined"], last["fills"]) == (
            4,
            2,
            1,
            1,
        )
        assert last["fill_usd"] == last["delay_usd"] == "-0.4"
        assert last["p95_protection_ms"] is None
        assert [g["side"] for g in result["groups"]] == ["buy", "sell"]
        assert all(
            g["wallet"] == identity("signed", "mainnet", bound.account_tag)[:16]
            for g in result["groups"]
        )
        assert bound.account_tag not in json.dumps(result)
        # A missing, crossed, stale or contradictory quote cannot supply a zero cost.
        for invalid in [None, quote(1200, 99), {**quote(1100, 99), "ask": 97}]:
            conn.execute(
                "UPDATE portfolio_strict_acknowledgements SET evidence=? WHERE trade_id=?",
                (json.dumps({**proof, "arrival_quote": invalid}), tid),
            )
            missing = quality.measure(conn, 1000, 3400)["entry"]
            assert (
                missing["arrival_samples"] == 0
                and missing["fill_usd"] is None
                and missing["filled_usd"] == "40"
            )
            assert missing["delay_usd"] is None and missing["fill_bps"] is None
        conn.execute(
            "UPDATE portfolio_strict_acknowledgements SET evidence=? WHERE trade_id=?",
            (json.dumps({**proof, "fill_price": 104}), tid),
        )
        assert quality.measure(conn, 1000, 3400)["entry"]["unknown"] == 1


@pytest.mark.parametrize("phase", ["leverage", "entry"])
@pytest.mark.parametrize("halt_during_wait", [True, False])
def test_waiting_for_signer_rechecks_halt_without_blocking_exits(
    phase: str, halt_during_wait: bool, venue: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    import threading

    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    venue.update_leverage.return_value = {"status": "ok"}

    def leverage() -> dict:
        return hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)

    def order() -> dict:
        return hl.market_order(
            "BTC",
            "long",
            1,
            95,
            testnet=False,
            entry_bound=bound,
            idempotency_key=f"{tid}:open",
        )

    if phase == "entry":
        assert leverage()["status"] == "ok"

    lock = threading.Lock()
    waiting = threading.Event()
    halted = threading.Event()
    after_wait = threading.Event()

    class Contended:
        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            if blocking:
                waiting.set()
            return lock.acquire(blocking, timeout)

        def release(self) -> None:
            lock.release()

    def status() -> tuple[bool, str]:
        if waiting.is_set():
            # An emergency order can use the signer while this read runs.
            assert lock.acquire(blocking=False)
            lock.release()
            after_wait.set()
        return not halted.is_set(), "halt" if halted.is_set() else "ok"

    monkeypatch.setattr(hl, "_HL_SUBMIT_LOCK", Contended())
    monkeypatch.setattr(risk, "is_trading_allowed", status)
    with ThreadPoolExecutor(max_workers=1) as worker:
        with lock:
            future = worker.submit(order if phase == "entry" else leverage)
            assert waiting.wait(5)
            if halt_during_wait:
                halted.set()
        response = future.result(timeout=5)
    assert after_wait.is_set() and not lock.locked()
    target = venue.bulk_orders if phase == "entry" else venue.update_leverage
    if halt_during_wait:
        assert "queued_authorization_changed" in response["error"]
        target.assert_not_called()
    else:
        assert response["status"] == "ok"
        target.assert_called_once()


@pytest.mark.parametrize("bad", [0, 1.1, -1, float("nan"), True])
def test_invalid_leverage_cannot_be_normalized_into_permission(
    venue: Mock, bad: float
) -> None:
    tid = _registered()
    bound = hl.strict_bound(**{**_terms(), "trade_id": tid})
    assert "error" in hl.set_leverage("BTC", bad, testnet=False, entry_bound=bound)
    venue.update_leverage.assert_not_called()
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM portfolio_strict_preflights").fetchone()


def _wallet_admission(amount: float, book: str = "main") -> tuple[bool, str]:
    return risk.check_live_portfolio_budget(
        "BTC",
        "long",
        add_risk_usd=1,
        add_notional_usd=amount,
        equity=10000,
        book=book,
        require_mainnet=True,
        leverage=1,
    )


def test_display_and_final_order_apply_same_locked_caps(venue: Mock) -> None:
    from forven.db import kv_get, kv_set
    from forven.portfolio import read_model

    settings = {
        "live_portfolio_budget_enabled": False,
        "live_max_total_open_risk_pct": 40,
        "live_max_book_margin_pct": 93,
    }
    kv_set("forven:settings", settings)
    view = read_model.snapshot()
    assert view["available"], view["reasons"]
    assert view["budget"]["limit_usd"] == "500"
    assert view["wallets"][0]["remaining_usd"] == "8000"
    assert _wallet_admission(8000)[0]
    assert not _wallet_admission(8000.01)[0]
    assert kv_get("forven:settings") == settings

    kv_set(
        "forven:settings",
        {
            **settings,
            "live_max_total_open_risk_pct": 1.5,
            "live_max_book_margin_pct": 40,
        },
    )
    state = kv_get("daemon_state")
    account = state["exchange_account"]
    account["totalMarginUsed"] = account["entry_wallets"]["main"]["totalMarginUsed"] = (
        3950
    )
    kv_set("daemon_state", state)
    view = read_model.snapshot()
    assert view["budget"]["limit_usd"] == "150"
    assert view["wallets"] == [
        dict(
            book="main",
            equity_usd="10000",
            reported_margin_usd="3950",
            local_margin_usd="0",
            charged_usd="3950",
            limit_usd="4000",
            remaining_usd="50",
        )
    ]
    assert _wallet_admission(50)[0]
    assert not _wallet_admission(51)[0]
    bound = hl.strict_bound(**{**_terms(), "trade_id": _registered()})
    assert (
        "portfolio_budget"
        in hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["error"]
    )
    venue.update_leverage.assert_not_called()
    venue.bulk_orders.assert_not_called()


@pytest.mark.parametrize("amount", [-1, "bad", True, "Infinity"])
def test_invalid_risk_limit_never_becomes_default_capacity(
    venue: Mock, amount: object
) -> None:
    from forven.db import kv_set
    from forven.portfolio import read_model

    kv_set("forven:settings", {"live_max_total_open_risk_pct": amount})
    view = read_model.snapshot()
    assert "risk_settings_invalid" in view["reasons"]
    assert view["budget"]["remaining_usd"] is view["budget"]["limit_usd"] is None
    bound = hl.strict_bound(**{**_terms(), "trade_id": _registered()})
    assert (
        "risk_settings_invalid"
        in hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["error"]
    )
    venue.update_leverage.assert_not_called()


@pytest.mark.parametrize("missing", ["wallet", "field", "total", "source", "receipt"])
def test_missing_or_inconsistent_wallet_blocks_entry(venue: Mock, missing: str) -> None:
    from forven.db import kv_get, kv_set
    from forven.portfolio import read_model

    state = kv_get("daemon_state")
    account = state["exchange_account"]
    if missing == "wallet":
        del account["entry_wallets"]
    elif missing == "field":
        del account["entry_wallets"]["main"]["totalMarginUsed"]
    elif missing == "total":
        account["totalNtlPos"] = 42
    elif missing == "source":
        account["books"] = {"main": 10000}
    else:
        account["exposure_verified"] = False
    kv_set("daemon_state", state)
    expected = (
        "wallet_totals_changed" if missing == "total" else "wallet_margin_unknown"
    )
    view = read_model.snapshot()
    assert expected in view["reasons"] and not view["wallets"]
    assert not _wallet_admission(10)[0]
    bound = hl.strict_bound(**{**_terms(), "trade_id": _registered()})
    assert (
        expected in hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["error"]
    )
    venue.update_leverage.assert_not_called()
    venue.bulk_orders.assert_not_called()


def test_book_room_cannot_be_borrowed_from_another_wallet(venue: Mock) -> None:
    from forven.db import kv_get, kv_set
    from forven.portfolio import read_model

    state = kv_get("daemon_state")
    account = state["exchange_account"]
    account.update(
        source="books_only",
        books={"long": 100, "short": 9900},
        totalMarginUsed=20,
        entry_wallets={
            "long": dict(accountValue=100, totalMarginUsed=20, totalNtlPos=0),
            "short": dict(accountValue=9900, totalMarginUsed=0, totalNtlPos=0),
        },
    )
    kv_set("daemon_state", state)
    assert [
        (w["book"], w["remaining_usd"]) for w in read_model.snapshot()["wallets"]
    ] == [("long", "60"), ("short", "7920")]
    assert _wallet_admission(60, "long")[0]
    assert not _wallet_admission(61, "long")[0]
    assert _wallet_admission(61, "short")[0]
    assert not _wallet_admission(61)[0]
    account["books"].update(long=9900, short=100)
    kv_set("daemon_state", state)
    assert not _wallet_admission(1, "short")[0]
    assert "wallet_totals_changed" in read_model.snapshot()["reasons"]
    account.update(source="books_aggregate", books={"long": 100, "master": 9900})
    account["entry_wallets"]["master"] = account["entry_wallets"].pop("short")
    kv_set("daemon_state", state)
    assert read_model.snapshot()["wallets"][1]["remaining_usd"] is None
    assert not _wallet_admission(1, "master")[0]


@pytest.mark.parametrize("raw", [None, "n/a", True, "0"])
def test_wallet_defaults_cannot_turn_missing_evidence_into_room(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, raw: object
) -> None:
    from forven import daemon
    from forven.portfolio.limits import verified_wallets

    margin = {"accountValue": "100", "totalNtlPos": "0"}
    if raw is not None:
        margin["totalMarginUsed"] = raw
    monkeypatch.setattr(
        hl, "_get_account_info_client", lambda testnet: (Mock(), "local")
    )
    monkeypatch.setattr(
        hl,
        "_with_breaker",
        lambda *a, **kw: {"marginSummary": margin, "assetPositions": []},
    )
    monkeypatch.setattr(hl, "_extract_spot_usdc_balance", lambda info, addr: (0, 0))
    receipt = hl.get_account_value(testnet=False, require_connection=True)
    assert receipt["exposure_verified"] is (raw == "0")
    stored = daemon._normalize_exchange_account_snapshot(receipt, testnet=False)
    for _ in range(2):
        if raw == "0":
            assert verified_wallets(stored)["main"]["totalMarginUsed"] == "0"
        else:
            with pytest.raises(ValueError, match="wallet_margin_unknown"):
                verified_wallets(stored)
        stored = daemon._normalize_exchange_account_snapshot(stored, testnet=False)


@pytest.mark.parametrize("reserve", [True, False])
def test_daemon_preserves_main_routed_long_margin_once(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, reserve: bool
) -> None:
    from forven import daemon
    from forven.exchange import books
    from forven.portfolio.limits import verified_wallets

    monkeypatch.setattr(daemon, "_equity_includes_master", lambda: reserve)
    monkeypatch.setattr(daemon, "_BOOK_EQUITY_CACHE", {})
    monkeypatch.setattr(daemon, "_BOOK_CLEAN_ZERO_STREAK", {})
    monkeypatch.setattr(daemon, "_BOOK_CACHE_SCOPE", None)
    monkeypatch.setattr(daemon, "_LAST_BOOKS_ENABLED", False)
    monkeypatch.setattr(daemon, "_BOOKS_DISABLED_STREAK", 0)
    monkeypatch.setattr(books, "books_enabled", lambda: True)
    monkeypatch.setattr(
        books, "active_book_addresses", lambda: [("long", None), ("short", "s")]
    )
    read = Mock(
        side_effect=[
            {"accountValue": 100.003, "totalMarginUsed": 79.1, "totalNtlPos": 125},
            {"accountValue": 200, "totalMarginUsed": 20, "totalNtlPos": 30},
        ]
    )
    monkeypatch.setattr(daemon, "get_account_value", read)
    state = daemon._book_aware_account_value(testnet=False)
    stored = daemon._normalize_exchange_account_snapshot(state, testnet=False)
    assert read.call_count == 2
    assert stored["books"] == {"long": 100, "short": 200}
    assert stored["totalMarginUsed"] == pytest.approx(99.1)
    assert verified_wallets(stored)["long"] == {
        "accountValue": "100.003",
        "totalMarginUsed": "79.1",
        "totalNtlPos": "125",
    }


@pytest.mark.parametrize(
    "change",
    [
        {"last_reconcile": None},
        {"last_reconcile": 1},
        {"last_reconcile": 4000000000},
        {"last_reconcile_scope": None},
        {"last_reconcile_scope": "different"},
        {"last_reconcile_error": "read failed"},
        {"reconciliation_issues": 1},
        {"last_reconcile_status": "error"},
        {"recovery_network": "testnet"},
        {"recovery_status": "exchange_unreachable"},
        {"last_reconcile_status": "rolled_back"},
    ],
)
def test_dashboard_refresh_cannot_renew_broker_reconciliation(
    venue: Mock, change: dict
) -> None:
    import time
    from forven.db import kv_get, kv_set
    from forven.portfolio import read_model

    state = kv_get("daemon_state")
    assert read_model.snapshot()["reconciled_ms"]
    state.update(change, exchange_positions_synced_at=time.time())
    kv_set("daemon_state", state)
    reason = (
        "reconciliation_stale"
        if "last_reconcile" in change
        else "reconciliation_pending"
    )
    view = read_model.snapshot()
    assert reason in view["reasons"] and not view["available"]
    assert view["reconciled_ms"] is None and view["synced_ms"]
    assert (
        view["entry_permission"] == "held"
        and view["wallets"][0]["remaining_usd"] is None
    )
    bound = hl.strict_bound(**{**_terms(), "trade_id": _registered()})
    assert (
        reason in hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["error"]
    )
    venue.update_leverage.assert_not_called()


@pytest.mark.parametrize("book", ["old-wallet", "master"])
def test_unverified_existing_book_cannot_disappear_at_the_order_boundary(
    venue: Mock, book: str
) -> None:
    from forven.portfolio import read_model

    with get_db() as conn:
        _insert_open(conn, "OTHER", "BTC", "long", 100, 1, stop=95, book=book)
        conn.execute("UPDATE trades SET fill_entry_price=100 WHERE id='OTHER'")
    view = read_model.snapshot()
    assert "wallet_margin_unknown" in view["reasons"]
    allowed, reason = _wallet_admission(1)
    assert not allowed and "unverified wallet" in reason


@pytest.mark.parametrize("books_enabled", [True, False])
def test_missing_routing_read_is_not_a_clean_master_cycle(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, books_enabled: bool
) -> None:
    from forven.exchange import books

    send = Mock()
    monkeypatch.setattr(risk, "get_db", Mock(side_effect=OSError("busy")))
    monkeypatch.setattr(risk, "reconcile_exchange_positions", send)
    monkeypatch.setattr(books, "books_enabled", lambda: books_enabled)
    monkeypatch.setattr(books, "active_book_addresses", lambda: [("long", None)])
    result = risk.reconcile_all_books(testnet=False)
    assert result.get("error") and result["synced"] is False
    send.assert_not_called()


@pytest.mark.parametrize("changed", [True, False])
def test_startup_proof_is_bound_to_one_wallet_for_the_entire_read(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    from forven import daemon

    state = {"last_reconcile_scope": "old"}
    identity = ["one"]

    def reconcile(**kwargs: object) -> dict:
        if changed:
            identity[0] = "two"
        return {
            "exchange_open": 0,
            "testnet": False,
            "synced": True,
            "discrepancies": [],
        }

    monkeypatch.setattr(daemon, "_get_testnet", lambda: False)
    monkeypatch.setattr(daemon, "account_scope", lambda network: identity[0])
    monkeypatch.setattr(daemon, "get_execution_mode", lambda: "live")
    monkeypatch.setattr(daemon, "_exchange_credentials_status", lambda: (True, None))
    monkeypatch.setattr(daemon, "_count_sub_account_holdings", lambda testnet: (0, 0))
    monkeypatch.setattr(daemon, "get_positions", lambda testnet: {"positions": []})
    monkeypatch.setattr(daemon, "get_open_orders", lambda testnet: [])
    monkeypatch.setattr(
        daemon,
        "get_account_value",
        lambda **k: {"accountValue": 1000, "totalMarginUsed": 0, "totalNtlPos": 0},
    )
    monkeypatch.setattr(daemon, "sync_from_trades", lambda: 0)
    monkeypatch.setattr(daemon, "reconcile_all_books", reconcile)
    daemon.run_startup_recovery_preflight(state)
    assert state.get("last_reconcile_scope") == (None if changed else "one")
    assert state["recovery_active"] is changed


def test_fresh_display_but_stalled_price_worker_blocks_new_risk(venue: Mock) -> None:
    from forven.db import kv_get, kv_set
    from forven.portfolio import read_model

    state = kv_get("daemon_state")
    state["last_tick_ts"] = 1
    kv_set("daemon_state", state)
    assert read_model.snapshot()["entry_permission"] == "held"
    bound = hl.strict_bound(**{**_terms(), "trade_id": _registered()})
    assert (
        "stale_mark"
        in hl.set_leverage("BTC", 1, testnet=False, entry_bound=bound)["error"]
    )
    venue.update_leverage.assert_not_called()


@pytest.mark.parametrize("netted", [True, False])
@pytest.mark.parametrize(
    "terms,clean",
    [
        ({"reduceOnly": True}, True),
        ({"reduceOnly": True, "children": [{"reduceOnly": True}]}, True),
        ({"reduceOnly": False}, False),
        ({}, False),
        ({"reduceOnly": "false"}, False),
        ({"reduceOnly": True, "children": [{"reduceOnly": False}]}, False),
        ({"reduceOnly": True, "reduce_only": False}, False),
    ],
)
def test_resting_risk_is_held_even_on_flat_wallet_and_never_cancelled_by_reconciliation(
    venue: Mock, monkeypatch: pytest.MonkeyPatch, netted: bool, terms: dict, clean: bool
) -> None:
    from forven import live_netting

    order = {"coin": "BTC", "oid": 77, **terms}
    monkeypatch.setattr(risk, "_live_netting_on", lambda: netted)
    monkeypatch.setattr(hl, "get_open_orders", lambda **kwargs: [order])
    monkeypatch.setattr(hl, "get_positions", lambda **kwargs: {"positions": []})
    cancelled = Mock()
    monkeypatch.setattr(hl, "cancel_order", cancelled)
    # Verify that the existing maintenance pass still runs on a shared book.
    sweep = Mock()
    monkeypatch.setattr(live_netting, "sweep", sweep)
    result = risk.reconcile_exchange_positions(testnet=False)
    assert "error" not in result, result
    assert result["synced"] is clean
    assert [d["type"] for d in result["discrepancies"]] == (
        [] if clean else ["working_order_unverified"]
    )
    assert sweep.call_count == int(netted)
    cancelled.assert_not_called()
    venue.bulk_orders.assert_not_called()
    if not clean:
        assert risk._get_reduce_only_orders_for_asset([order], "BTC") == []
        assert risk._cancel_reduce_only_orders_for_asset(
            "BTC",
            testnet=False,
            open_orders=[order],
            only_oids={"77"},
        ) == ([], [order])
        cancelled.assert_not_called()


def test_netting_schema_and_route_are_bound_to_database(
    forven_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven import db, live_netting
    from forven.sim import clock

    settings = Mock(return_value={"live_netting_enabled": True})
    monkeypatch.setattr(live_netting, "kv_get", settings)
    monkeypatch.setattr(live_netting, "_books_on", lambda: False)
    monkeypatch.setattr(clock, "is_sim_active", lambda: False)
    live_netting._invalidate_enabled()
    live_netting._ensure_schema()
    assert live_netting.enabled()
    other = tmp_path / "second-profile.db"
    assert other != forven_db
    other.touch()
    monkeypatch.setattr(db, "FORVEN_DB", other)
    settings.side_effect = RuntimeError("locked")
    assert not live_netting.enabled()
    assert settings.call_count == 2
    live_netting._ensure_schema()
    with get_db() as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM live_netting_mismatch").fetchone()[0]
            == 0
        )
