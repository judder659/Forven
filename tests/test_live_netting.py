"""Live netting engine: many live strategies share one exchange position per coin.

A fake exchange stands in for Hyperliquid: one signed position per coin, resting
reduce-only stops, and a record of every order. The tests cover the orders the
engine sends, the disaster stop, the books-versus-exchange check, slots, and the
places the rest of Forven hands over to the engine.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from forven import live_netting as netting
from forven.db import get_db, init_db, kv_set
from forven.exchange.entry_guard import account_tag

NOW = datetime.now(timezone.utc)


class FakeExchange:
    """One net position per coin, like a Hyperliquid account."""

    def __init__(self) -> None:
        self.positions: dict[str, float] = {}
        self.mids: dict[str, float] = {"SOL": 200.0, "ETH": 3000.0}
        self.stops: dict[str, dict] = {}
        self.orders: list[dict] = []
        self.cancelled: list[str] = []
        self.fills: list[dict] = []
        self.next_oid = 1000
        self.reject_stop: str | None = None
        self.reject_order: str | None = None
        self.min_usd: float | None = None  # the venue's minimum order value, when a test sets one

    def _under_min(self, asset, size) -> bool:
        return self.min_usd is not None and size * self.mids[asset] < self.min_usd

    def _oid(self) -> str:
        self.next_oid += 1
        return str(self.next_oid)

    # --- reads
    def get_positions(self, testnet=True, **_):
        return {"positions": [
            {"position": {"coin": coin, "szi": str(size)}} for coin, size in self.positions.items() if size
        ]}

    def get_open_orders(self, testnet=True, **_):
        return [
            {"coin": stop["coin"], "oid": int(oid), "reduceOnly": True, "sz": stop["size"]}
            for oid, stop in self.stops.items()
        ]

    def get_all_mids(self, testnet=True):
        return dict(self.mids)

    def get_user_fills(self, testnet=True, **_):
        return list(self.fills)

    # --- writes
    def market_order(self, asset, side, size, stop_loss_price=None, take_profit_price=None,
                     idempotency_key=None, testnet=True, vault_address=None, maintenance=None, repair_check=None,
                     testnet_sizing_check=None, close_lot=None, crossing_book=None):
        if close_lot is not None:
            trade_id, requested = close_lot
            with get_db() as conn:
                lot = conn.execute("SELECT * FROM trades WHERE id=? AND status='OPEN'", (trade_id,)).fetchone()
            assert lot and lot["asset"] == asset and lot["size"] == requested and 0 < size <= requested
        if testnet_sizing_check:
            testnet_sizing_check()
        if repair_check:
            repair_check("0x" + "1" * 40, testnet)
        if self.reject_order:
            return {"error": self.reject_order}
        if self._under_min(asset, size):
            raise RuntimeError("HyperLiquid refused the order: Order must have minimum value of $10. asset=1")
        buy = str(side).upper() in ("B", "BUY", "LONG")
        self.positions[asset] = self.positions.get(asset, 0.0) + (size if buy else -size)
        oid = self._oid()
        self.orders.append({
            "kind": "market", "coin": asset, "buy": buy, "size": size, "stop": stop_loss_price,
            "target": take_profit_price, "reduce_only": False,
        })
        return {
            "status": "ok", "mid": self.mids[asset], "entry_price": self.mids[asset],
            "requested_size": size, "filled_size": size, "entry_order_id": oid, "order_id": oid,
        }

    def close_position(self, asset, size, side="sell", testnet=True, vault_address=None, slippage_bps=None,
                       idempotency_key=None, repair_check=None, close_lot=None, expected_wallet=None):
        if expected_wallet is not None:
            assert expected_wallet == (testnet, account_tag("0x" + "1" * 40))
        if close_lot:
            assert close_lot[0] and close_lot[1] >= size
        if repair_check:
            repair_check("0x" + "1" * 40, testnet)
        buy = str(side).lower() in ("b", "buy")
        held = self.positions.get(asset, 0.0)
        reducible = max(-held, 0.0) if buy else max(held, 0.0)
        if reducible <= 0:
            return {"error": "Reduce only order would increase position"}
        filled = min(size, reducible)
        if self._under_min(asset, filled) and filled < abs(held) - 1e-12:
            # Reduce-only under the minimum goes through only when it closes the whole position.
            raise RuntimeError("HyperLiquid refused the order: Order must have minimum value of $10. asset=1")
        self.positions[asset] = held + (filled if buy else -filled)
        self.orders.append({"kind": "close", "coin": asset, "buy": buy, "size": filled, "reduce_only": True})
        return {
            "status": "ok", "mid": self.mids[asset], "close_price": self.mids[asset],
            "exit_price": self.mids[asset], "requested_size": size, "filled_size": filled,
        }

    def place_protective_stop(self, asset, position_direction, size, stop_loss_price, *, testnet=True,
                              vault_address=None, expected_wallet=None):
        if expected_wallet is not None:
            assert expected_wallet == (testnet, account_tag("0x" + "1" * 40))
        if self.reject_stop:
            return {"error": self.reject_stop}
        oid = self._oid()
        self.stops[oid] = {"coin": asset, "direction": position_direction, "size": size, "price": stop_loss_price}
        return {"status": "ok", "stop_order_id": oid, "order_id": oid, "stop_loss": stop_loss_price}

    def cancel_order(self, asset, oid, testnet=True, vault_address=None, *, protective_cleanup=False, expected_wallet=None):
        if expected_wallet is not None:
            assert expected_wallet == (testnet, account_tag("0x" + "1" * 40))
        self.cancelled.append(str(oid))
        self.stops.pop(str(oid), None)
        return {"status": "ok"}

    def fire_stop(self, oid: str) -> None:
        stop = self.stops.pop(oid)
        self.fills.append({"oid": int(oid), "px": str(stop["price"]), "sz": str(stop["size"]), "coin": stop["coin"]})
        self.positions[stop["coin"]] = 0.0


@pytest.fixture()
def ex(monkeypatch):
    import forven.exchange.hyperliquid as hl
    import forven.notifications as notifications
    import forven.sim.clock as clock

    init_db()
    fake = FakeExchange()
    for name in ("get_positions", "get_open_orders", "get_all_mids", "get_user_fills", "market_order",
                 "close_position", "place_protective_stop", "cancel_order"):
        monkeypatch.setattr(hl, name, getattr(fake, name))
    monkeypatch.setattr(hl, "resolve_configured_testnet", lambda default_testnet=True: True)
    monkeypatch.setattr(hl, "_configured_main_wallet", lambda: "0x" + "1" * 40)
    monkeypatch.setattr(clock, "is_sim_active", lambda: False)
    fake.alerts = []
    monkeypatch.setattr(
        notifications, "emit_notification",
        lambda event, **kw: fake.alerts.append({"event": event, **kw}) or {},
    )
    netting._schema_ready[0] = False
    netting._last_order_at.clear()
    netting._filled_closes.clear()
    netting._coin_locks.clear()
    kv_set(netting.SETTINGS_KV_KEY, {"live_netting_enabled": True})
    netting._invalidate_enabled()
    yield fake
    kv_set(netting.SETTINGS_KV_KEY, {})
    netting._invalidate_enabled()


def _row(trade_id: str, sid: str, direction: str, size: float, stop: float | None, *, coin: str = "SOL",
         entry: float = 200.0, netted: bool = True, extra: dict | None = None, hours_ago: float = 1.0) -> None:
    sd: dict = {"kernel_managed": True, "netting": netted, **(extra or {})}
    if stop is not None:
        sd["stop_loss_price"] = stop
    with get_db() as conn:
        conn.execute(
            "INSERT INTO trades (id, strategy, strategy_id, asset, direction, entry_price, size, status, "
            "execution_type, signal_data, leverage, opened_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', 'live', ?, 1, ?)",
            (trade_id, sid, sid, coin, direction, entry, size, json.dumps(sd),
             (NOW - timedelta(hours=hours_ago)).isoformat()),
        )


def _close_row(trade_id: str) -> None:
    with get_db() as conn:
        conn.execute("UPDATE trades SET status = 'CLOSED', closed_at = ? WHERE id = ?",
                     (datetime.now(timezone.utc).isoformat(), trade_id))


def _status(trade_id: str) -> str:
    with get_db() as conn:
        return str(conn.execute("SELECT status FROM trades WHERE id = ?", (trade_id,)).fetchone()["status"])


def _settle() -> None:
    """Let the sweep look at a coin an order has just gone through."""
    netting._last_order_at.clear()
    netting._filled_closes.clear()


# --- the switch -----------------------------------------------------------------


def test_when_off_every_call_goes_straight_to_the_exchange(ex):
    kv_set(netting.SETTINGS_KV_KEY, {})
    netting._invalidate_enabled()
    assert netting.enabled() is False
    assert netting.sweep() == {}

    netting.market_order("SOL", "long", 1.0, stop_loss_price=190.0, take_profit_price=220.0, testnet=True)
    assert ex.orders[-1]["stop"] == 190.0 and ex.orders[-1]["target"] == 220.0  # legacy bracket intact
    netting.close_position("SOL", 1.0, "sell", testnet=True)
    assert ex.orders[-1] == {"kind": "close", "coin": "SOL", "buy": False, "size": 1.0, "reduce_only": True}


def test_it_cannot_be_turned_off_while_a_live_position_is_open(ex):
    _row("T1", "S1", "long", 1.0, 190.0)
    with pytest.raises(ValueError, match="live position"):
        netting.set_enabled(False)
    assert netting.enabled() is True
    _close_row("T1")
    assert netting.set_enabled(False)["enabled"] is False
    assert netting.enabled() is False


def _legacy_position(ex) -> None:
    """One live trade opened under the old rules, its own stop and target resting."""
    kv_set(netting.SETTINGS_KV_KEY, {})
    netting._invalidate_enabled()
    ex.stops["501"] = {"coin": "SOL", "direction": "long", "size": 1.0, "price": 190.0}
    ex.stops["502"] = {"coin": "SOL", "direction": "long", "size": 1.0, "price": 230.0}
    _row("T1", "S1", "long", 1.0, 190.0, netted=False, extra={
        "exchange_stop_order_id": "501", "exchange_take_profit_order_id": "502",
        "take_profit_price": 230.0, "exchange_stop_requested": True,
    })
    ex.positions["SOL"] = 1.0


def test_turning_it_on_takes_over_the_open_positions(ex):
    _legacy_position(ex)
    out = netting.set_enabled(True)
    assert out["enabled"] is True and out["takeover"]["taken_over"] == ["T1"]
    assert netting.enabled() is True
    # The disaster stop is in place and the trade's own orders are gone.
    assert [s["price"] for s in ex.stops.values()] == [pytest.approx(190.0 * 0.995)]
    assert sorted(ex.cancelled) == ["501", "502"]
    row = netting.open_rows("SOL")[0]
    assert row["signal_data"]["netting"] is True and row["signal_data"]["exchange_stop_requested"] is False
    assert (row["stop_price"], row["target_price"]) == (190.0, 230.0)  # Forven now enforces both
    assert netting.sweep()["mismatched"] == []


def test_a_refused_disaster_stop_leaves_everything_as_it_was(ex):
    _legacy_position(ex)
    ex.reject_stop = "would immediately trigger"
    with pytest.raises(ValueError, match="Nothing was changed"):
        netting.set_enabled(True)
    assert netting.enabled() is False
    assert sorted(ex.stops) == ["501", "502"] and not ex.cancelled  # its own stop still protects it
    assert netting.open_rows("SOL")[0]["signal_data"]["netting"] is False


def test_it_will_not_take_over_a_coin_whose_books_differ_from_the_exchange(ex):
    _legacy_position(ex)
    ex.positions["SOL"] = 0.5
    with pytest.raises(ValueError, match="Nothing was changed"):
        netting.set_enabled(True)
    assert netting.enabled() is False and sorted(ex.stops) == ["501", "502"]


def test_it_stays_off_while_direction_books_are_on(ex, monkeypatch):
    from forven.exchange import books

    kv_set(netting.SETTINGS_KV_KEY, {})
    netting._invalidate_enabled()
    monkeypatch.setattr(books, "books_enabled", lambda settings=None: True)
    with pytest.raises(ValueError, match="direction books"):
        netting.set_enabled(True)
    kv_set(netting.SETTINGS_KV_KEY, {"live_netting_enabled": True})
    netting._invalidate_enabled()
    assert netting.enabled() is False  # even if the stored switch says on
    assert netting.active_for("0xsubaccount") is False


# --- on by default --------------------------------------------------------------


def _never_chosen() -> None:
    kv_set(netting.SETTINGS_KV_KEY, {})
    netting._invalidate_enabled()
    netting._auto_last_try[0] = 0.0


def test_an_install_that_never_chose_is_switched_on(ex):
    _never_chosen()
    assert netting.enabled() is False
    assert netting.auto_activate() == "activated"
    assert netting.enabled() is True
    assert [a["event"] for a in ex.alerts] == ["live_netting_auto_activated"]
    assert netting.auto_activate() is None  # nothing more to do


def test_switching_on_by_default_takes_over_open_positions(ex):
    _legacy_position(ex)
    netting._auto_last_try[0] = 0.0
    assert netting.auto_activate() == "activated"
    assert [s["price"] for s in ex.stops.values()] == [pytest.approx(190.0 * 0.995)]
    assert sorted(ex.cancelled) == ["501", "502"]
    assert "1 open live position" in ex.alerts[-1]["summary"]


def test_a_takeover_that_cannot_be_done_cleanly_changes_nothing_and_waits(ex):
    _legacy_position(ex)
    netting._auto_last_try[0] = 0.0
    ex.reject_stop = "would immediately trigger"
    assert netting.auto_activate().startswith("waiting")
    assert netting.enabled() is False
    assert sorted(ex.stops) == ["501", "502"] and not ex.cancelled
    assert ex.alerts[-1]["event"] == "live_netting_auto_activation_waiting"
    ex.reject_stop = None
    assert netting.auto_activate() is None  # not hammered: waits for the retry interval
    netting._auto_last_try[0] = 0.0
    assert netting.auto_activate() == "activated"


def test_an_operator_who_turned_it_off_is_left_alone(ex):
    assert netting.set_enabled(False)["enabled"] is False
    netting._auto_last_try[0] = 0.0
    assert netting.auto_activate() is None
    assert netting.enabled() is False


def test_it_is_not_switched_on_by_default_while_direction_books_are_on(ex, monkeypatch):
    from forven.exchange import books

    _never_chosen()
    monkeypatch.setattr(books, "books_enabled", lambda settings=None: True)
    kv_set(netting.BOOKS_NOTICE_KV_KEY, None)
    assert netting.auto_activate() is None
    assert netting.enabled() is False
    assert netting.auto_activate() is None
    # Told once how to switch, not on every pass.
    assert [a["event"] for a in ex.alerts] == ["live_netting_books_on"]


def test_the_daemon_only_switches_an_install_that_can_trade(ex, monkeypatch):
    from forven import daemon

    _never_chosen()
    monkeypatch.setattr(daemon, "_exchange_credentials_status", lambda: (False, "no key"))
    assert daemon._run_live_netting() is None
    assert netting.enabled() is False
    monkeypatch.setattr(daemon, "_exchange_credentials_status", lambda: (True, None))
    assert daemon._run_live_netting() is not None
    assert netting.enabled() is True


def test_turning_it_off_asks_for_the_typed_phrase_and_on_does_not(ex):
    from fastapi import HTTPException

    from forven.routers import live_netting as router

    with pytest.raises(HTTPException) as refused:
        router.switch_live_netting(router.LiveNettingSwitchBody(enabled=False))
    assert refused.value.status_code == 400 and netting.enabled() is True
    assert router.switch_live_netting(
        router.LiveNettingSwitchBody(enabled=False, confirm="one per coin")
    )["enabled"] is False
    assert router.switch_live_netting(router.LiveNettingSwitchBody(enabled=True))["enabled"] is True


def test_a_failed_read_keeps_the_last_known_switch(ex, monkeypatch):
    assert netting.enabled() is True
    netting._enabled_cache["at"] = 0.0

    def locked(*_a, **_k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(netting, "kv_get", locked)
    assert netting.enabled() is True


# --- orders ---------------------------------------------------------------------


def test_entries_carry_no_stop_and_longs_and_shorts_net_on_the_exchange(ex):
    netting.market_order("SOL", "long", 1.0, stop_loss_price=190.0, take_profit_price=230.0, testnet=True)
    netting.market_order("SOL", "long", 0.5, stop_loss_price=195.0, testnet=True)
    netting.market_order("SOL", "short", 0.4, stop_loss_price=215.0, testnet=True)
    assert ex.positions["SOL"] == pytest.approx(1.1)
    assert all(o["stop"] is None and o["target"] is None for o in ex.orders)


def _confirmed_offset() -> None:
    _row("T-LONG", "S1", "long", 1.0, 190.0)
    _row("T-SHORT", "S2", "short", 1.0, 215.0)
    with get_db() as conn:
        conn.execute("UPDATE trades SET fill_entry_price=entry_price WHERE id IN ('T-LONG','T-SHORT')")


def test_closing_a_trade_others_net_against_moves_the_position_through_zero(ex):
    _confirmed_offset()
    ex.positions["SOL"] = 0.0  # one long and one short: the exchange holds nothing

    result = netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T-LONG")
    assert result["netting_close_mode"] == "through_zero"
    assert result["exit_price"] == 200.0 and result["filled_size"] == 1.0
    assert ex.positions["SOL"] == pytest.approx(-1.0)  # what is left is the short
    assert ex.orders[-1]["reduce_only"] is False


def test_closing_into_a_same_side_position_stays_reduce_only(ex):
    _row("T1", "S1", "long", 1.0, 190.0)
    _row("T2", "S2", "long", 0.5, 195.0)
    ex.positions["SOL"] = 1.5
    result = netting.close_position("SOL", 0.5, "sell", testnet=True, trade_id="T2")
    assert result["netting_close_mode"] == "reduce"
    assert ex.orders[-1]["reduce_only"] is True and ex.positions["SOL"] == pytest.approx(1.0)


def test_a_second_close_for_the_same_trade_is_refused(ex):
    _row("T1", "S1", "long", 1.0, 190.0)
    _row("T2", "S2", "long", 1.0, 195.0)
    ex.positions["SOL"] = 2.0
    assert "error" not in netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T1")
    again = netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T1")
    assert again.get("netting_close_refused") and "error" in again
    assert ex.positions["SOL"] == pytest.approx(1.0)  # the other strategy's part is untouched

    _close_row("T1")
    late = netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T1")
    assert "already closed" in late["error"] and ex.positions["SOL"] == pytest.approx(1.0)


def test_a_failed_close_frees_the_trade_for_a_retry(ex):
    _confirmed_offset()
    ex.reject_order = "liquidity guard"
    assert netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T-LONG")["error"] == "liquidity guard"
    ex.reject_order = None
    assert "error" not in netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T-LONG")


def test_a_close_never_opens_exposure_the_books_cannot_explain(ex):
    # The books say long 1; the exchange holds nothing (closed by hand on the venue).
    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 0.0
    held = netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T1")
    assert "does not match the books" in held["error"] and not ex.orders

    _settle()
    netting.sweep()
    netting.sweep()  # confirmed on the second look
    assert "SOL" in netting.mismatches(confirmed_only=True)
    booked = netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T1")
    assert booked["netting_close_mode"] == "books_only" and booked["netting_unbacked_close"] is True
    assert not ex.orders and ex.positions["SOL"] == 0.0  # nothing was sent


def test_an_order_with_no_fill_price_is_settled_from_the_position(ex, monkeypatch):
    import forven.exchange.hyperliquid as hl

    real = ex.market_order

    def no_price(*args, **kwargs):
        out = real(*args, **kwargs)
        out["fill_price_unknown"] = True
        return out

    monkeypatch.setattr(hl, "market_order", no_price)
    filled = netting.market_order("SOL", "long", 1.0, testnet=True)
    assert filled["entry_price"] == 200.0 and filled["netting_fill_price_estimated"] is True
    assert "fill_price_unknown" not in filled

    def no_fill(asset, side, size, **kwargs):
        return {"status": "ok", "mid": 200.0, "entry_price": 204.0, "fill_price_unknown": True}

    monkeypatch.setattr(hl, "market_order", no_fill)
    assert "did not fill" in netting.market_order("SOL", "long", 1.0, testnet=True)["error"]


# --- the disaster stop ----------------------------------------------------------


def test_the_disaster_stop_sits_just_beyond_the_furthest_stop_on_the_net_side():
    rows = [
        {"side": 1, "size": 1.0, "stop_price": 190.0, "entry_price": 200.0},
        {"side": 1, "size": 1.0, "stop_price": 195.0, "entry_price": 200.0},
        {"side": -1, "size": 0.5, "stop_price": 215.0, "entry_price": 200.0},
    ]
    assert netting.disaster_level(rows, 1.5, 0.5) == ("long", pytest.approx(190.0 * 0.995))
    assert netting.disaster_level(rows, -0.5, 0.5) == ("short", pytest.approx(215.0 * 1.005))
    assert netting.disaster_level(rows, 0.0, 0.5) is None
    # A row with no stop of its own still gets a level, 10% from its entry.
    bare = [{"side": 1, "size": 1.0, "stop_price": None, "entry_price": 200.0}]
    assert netting.disaster_level(bare, 1.0, 0.5) == ("long", pytest.approx(180.0 * 0.995))


def test_the_disaster_stop_follows_the_books_place_before_cancel(ex):
    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 1.0
    assert netting.refresh_disaster_stop("SOL") == "placed"
    first = next(iter(ex.stops))
    assert ex.stops[first] == {"coin": "SOL", "direction": "long", "size": 1.0,
                               "price": pytest.approx(190.0 * 0.995)}
    assert netting.refresh_disaster_stop("SOL") == "kept"
    assert len(ex.stops) == 1 and not ex.cancelled

    _row("T2", "S2", "long", 0.5, 180.0)  # a lower stop joins: the disaster stop moves down and grows
    assert netting.refresh_disaster_stop("SOL") == "placed"
    assert ex.cancelled == [first] and len(ex.stops) == 1
    stop = next(iter(ex.stops.values()))
    assert stop["size"] == pytest.approx(1.5) and stop["price"] == pytest.approx(180.0 * 0.995)

    ex.reject_stop = "would immediately trigger"
    _row("T3", "S3", "long", 0.5, 170.0)
    assert netting.refresh_disaster_stop("SOL") == "failed"
    assert len(ex.stops) == 1  # the old one stays when the new one is refused
    assert ex.alerts[-1]["event"] == "live_netting_disaster_stop_failed"

    ex.reject_stop = None
    for trade_id in ("T1", "T2", "T3"):
        _close_row(trade_id)
    assert netting.refresh_disaster_stop("SOL") == "removed"
    assert not ex.stops


def test_a_cleanup_of_one_trades_orders_leaves_the_disaster_stop(ex):
    from forven.exchange import risk

    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 1.0
    netting.refresh_disaster_stop("SOL")
    disaster = next(iter(ex.stops))
    ex.stops["777"] = {"coin": "SOL", "direction": "long", "size": 1.0, "price": 150.0}  # a stray

    cancelled = risk.cancel_reduce_only_orders_for_asset("SOL", testnet=True)
    assert [c["oid"] for c in cancelled] == [777]
    assert disaster in ex.stops


# --- books against the exchange -------------------------------------------------


def test_a_matching_coin_is_clean_and_gets_its_stop(ex):
    _row("T1", "S1", "long", 1.0, 190.0)
    _row("T2", "S2", "short", 0.4, 215.0)
    ex.positions["SOL"] = 0.6
    out = netting.sweep()
    assert out["mismatched"] == [] and out["stops"] == {"SOL": "placed"}
    assert next(iter(ex.stops.values()))["size"] == pytest.approx(0.6)
    assert netting.coin_block_reason("SOL") is None


def test_a_difference_must_be_seen_twice_then_pauses_entries_on_that_coin(ex):
    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 0.4
    first = netting.sweep()
    assert first["mismatched"] == ["SOL"] and first["confirmed"] == []
    assert netting.coin_block_reason("SOL") is None  # could be an order in flight

    second = netting.sweep()
    assert second["confirmed"] == ["SOL"]
    assert "disagree on SOL" in netting.coin_block_reason("SOL")
    assert ex.alerts[-1]["event"] == "live_netting_mismatch"
    assert "entry skipped" in netting.market_order("SOL", "long", 1.0, testnet=True)["error"]
    assert not ex.orders  # the engine did not trade to "fix" it
    assert netting.coin_block_reason("ETH") is None

    ex.positions["SOL"] = 1.0  # resolved on the venue
    netting.sweep()
    assert netting.coin_block_reason("SOL") is None


def test_an_order_in_flight_is_not_a_difference(ex):
    _row("T1", "S1", "long", 1.0, 190.0)
    _row("T2", "S2", "long", 1.0, 195.0)
    ex.positions["SOL"] = 2.0
    netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T1")
    netting._last_order_at.clear()  # the settle wait is over, the row is still to be closed
    assert netting.sweep()["mismatched"] == []  # the filled close is already counted


def test_a_fired_disaster_stop_closes_every_row_at_its_fill(ex):
    _row("T1", "S1", "long", 1.0, 190.0)
    _row("T2", "S2", "long", 1.0, 195.0)
    _row("T3", "S3", "short", 0.5, 215.0)
    ex.positions["SOL"] = 1.5
    netting.sweep()
    oid = next(iter(ex.stops))
    ex.fire_stop(oid)  # Forven was down; the exchange sold the whole net position

    assert netting.sweep()["disaster_fired"] == []
    assert netting.sweep()["disaster_fired"] == ["SOL"]
    assert [_status(t) for t in ("T1", "T2", "T3")] == ["CLOSED"] * 3
    with get_db() as conn:
        exits = [r["exit_price"] for r in conn.execute("SELECT exit_price FROM trades ORDER BY id").fetchall()]
    assert exits == [pytest.approx(190.0 * 0.995)] * 3
    assert ex.alerts[-1]["event"] == "live_netting_disaster_stop_fired"
    assert netting.coin_block_reason("SOL") is None and netting.open_rows() == []


def test_reconcile_reports_by_net_position_and_never_touches_a_trade(ex):
    _row("T1", "S1", "long", 1.0, 190.0)
    _row("T2", "S2", "long", 1.0, 195.0)
    snapshot = {"positions": [{"asset": "SOL", "size": 2.0, "direction": "long"}], "open_orders": []}
    clean = netting.reconcile(snapshot, testnet=True)
    assert clean["synced"] is True and clean["sqlite_open"] == 2 and clean["netting"] is True

    short = {"positions": [{"asset": "SOL", "size": 1.0, "direction": "long"}], "open_orders": []}
    netting.reconcile(short, testnet=True)
    result = netting.reconcile(short, testnet=True)
    assert result["synced"] is False
    assert result["discrepancies"][0]["type"] == "netting_position_mismatch"
    assert [_status(t) for t in ("T1", "T2")] == ["OPEN", "OPEN"]


def test_the_reconciler_hands_the_master_wallet_to_the_engine(ex, monkeypatch):
    from forven.exchange import risk

    _row("T1", "S1", "long", 1.0, 190.0)
    _row("T2", "S2", "long", 1.0, 195.0)
    ex.positions["SOL"] = 2.0
    result = risk.reconcile_exchange_positions(testnet=True)
    assert result.get("netting") is True and result["synced"] is True
    assert [_status(t) for t in ("T1", "T2")] == ["OPEN", "OPEN"]  # the one-per-coin matcher did not run


def test_the_operator_can_trade_the_exchange_to_the_books_or_close_the_books(ex):
    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 0.5
    netting.sweep()
    netting.sweep()
    done = netting.resolve_mismatch("SOL", "trade_to_books")
    assert done["ok"] and ex.positions["SOL"] == pytest.approx(1.0)
    assert netting.coin_block_reason("SOL") is None

    ex.positions["SOL"] = 0.0
    _settle()
    netting.sweep()
    netting.sweep()
    with pytest.raises(ValueError, match="action must be"):
        netting.resolve_mismatch("SOL", "guess")
    closed = netting.resolve_mismatch("SOL", "close_books")
    assert closed["closed_trades"] == ["T1"] and _status("T1") == "CLOSED"

    _row("T2", "S2", "long", 1.0, 190.0)
    ex.positions["SOL"] = 0.99  # $2 apart: under the exchange minimum
    with pytest.raises(ValueError, match="minimum"):
        netting.resolve_mismatch("SOL", "trade_to_books")


def test_the_kill_switch_leftovers_are_closed_in_the_books(ex):
    _row("T1", "S1", "long", 1.0, 190.0)
    _row("T2", "S2", "short", 1.0, 215.0)  # these two offset: nothing on the exchange to flatten
    _row("T3", "S3", "long", 1.0, 2800.0, coin="ETH", entry=3000.0)
    ex.positions["ETH"] = 1.0  # still held: the flatten failed here, so its row stays
    assert sorted(netting.close_offset_rows_after_flatten()) == ["T1", "T2"]
    assert _status("T3") == "OPEN"


# --- slots ----------------------------------------------------------------------


def _strategy(sid: str, stage: str = "live_graduated") -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO strategies (id, name, type, symbol, stage, status) VALUES (?, ?, 'test', 'SOL/USDT', ?, ?)",
            (sid, sid, stage, stage),
        )


def _probation(sid: str, size_pct: float) -> None:
    with get_db() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS strategy_probation (strategy_id TEXT PRIMARY KEY, state TEXT, size_pct REAL)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO strategy_probation (strategy_id, state, size_pct) VALUES (?, 'active', ?)",
            (sid, size_pct),
        )


def _history(sid: str, start_h: float, end_h: float) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO trades (id, strategy, strategy_id, asset, direction, status, execution_type, opened_at, closed_at) "
            "VALUES (?, ?, ?, 'SOL', 'long', 'CLOSED', 'paper', ?, ?)",
            (f"H-{sid}-{start_h}", sid, sid, (NOW - timedelta(hours=start_h)).isoformat(),
             (NOW - timedelta(hours=end_h)).isoformat()),
        )


def test_slots_come_from_overlap_and_the_installs_own_balance(ex):
    for sid in ("S1", "S2", "S3"):
        _strategy(sid)
    # S1 and S2 overlap for most of the window; S3 joins briefly.
    _history("S1", 100, 0.1)
    _history("S2", 90, 0.1)
    _history("S3", 5, 4)

    roomy = netting.slot_state(10_000)
    assert (roomy["slots_wanted"], roomy["slots"], roomy["capital_bound"]) == (3, 3, False)  # 2 + 1 spare
    assert roomy["slot_usd"] == pytest.approx(10_000 / 3)

    tight = netting.slot_state(25, refresh=True)  # $25 can carry two $10 orders
    assert (tight["slots"], tight["slots_capital_cap"], tight["capital_bound"]) == (2, 2, True)

    slice_usd, meta = netting.slot_slice(10_000)
    assert meta["netting"] is True and meta["slots"] == 3 and slice_usd == pytest.approx(10_000 / 3)
    assert netting.slot_slice(None)[0] is None  # no balance: no size, never a guess


def test_probation_and_full_size_strategies_share_the_slots(ex):
    for sid in ("S1", "S2", "S3", "S4"):
        _strategy(sid)
    _probation("S3", 25.0)
    _probation("S4", 50.0)
    kv_set(netting.SETTINGS_KV_KEY, {"live_netting_enabled": True, "live_netting_slots_override": 2})

    plan = netting.slot_state(10_000)
    assert plan["slots"] == 2 and plan["override"] is True and plan["smallest_size_pct"] == 25.0
    assert netting.slot_admission("S1", 10_000)[0] is True

    _row("T1", "S1", "long", 1.0, 190.0)                                       # one full slot
    _row("T3", "S3", "long", 0.2, 190.0, extra={"probation": {"size_pct": 25.0}})  # a quarter
    assert netting.slots_in_use() == pytest.approx(1.25)
    ok, why = netting.slot_admission("S4", 10_000)  # a half fits in what is left
    assert ok, why
    ok, why = netting.slot_admission("S2", 10_000)  # a full one does not
    assert not ok and "all live slots are in use" in why


def test_agent_reports_fractional_usage_without_writing_a_plan(ex: FakeExchange) -> None:
    from forven.agents.tools_assistant import _tool_get_portfolio_status

    for n in range(7):
        sid = f"S{n}"
        _strategy(sid)
        _probation(sid, 25.0)
        _row(f"T{n}", sid, "short", 0.2, 210.0, extra={"probation": {"size_pct": 25.0}})
    kv_set(netting.SETTINGS_KV_KEY, {"live_netting_enabled": True, "live_netting_slots_override": 22})
    kv_set("daemon_state", {"account_equity": 10000.0})
    kv_set("forven:settings", {"max_concurrent_positions": 5})
    before = netting.kv_get(netting.SLOTS_KV_KEY)
    report = json.loads(_tool_get_portfolio_status())
    cap = report["live_capacity"]
    assert cap["mode"] == "netting_slots" and cap["available"]
    assert (cap["slots"], cap["in_use"], cap["cohort_size"]) == (22, 1.75, 7)
    assert "fixed position count does not apply" in cap["description"]
    assert netting.kv_get(netting.SLOTS_KV_KEY) == before and not ex.orders


def test_live_sizing_uses_a_slot_not_an_equal_share(ex):
    from forven.exchange import risk

    for sid in ("S1", "S2"):
        _strategy(sid)
    kv_set(netting.SETTINGS_KV_KEY, {"live_netting_enabled": True, "live_netting_slots_override": 5})
    slice_usd, meta = risk.live_equity_slice(1_000.0)
    assert slice_usd == pytest.approx(200.0) and meta["netting"] is True

    kv_set(netting.SETTINGS_KV_KEY, {})
    netting._invalidate_enabled()
    legacy, legacy_meta = risk.live_equity_slice(1_000.0)
    assert legacy == pytest.approx(500.0) and "netting" not in legacy_meta  # equity / 2 strategies


def test_two_strategies_may_hold_one_coin_and_the_position_cap_does_not_apply(ex, monkeypatch):
    from forven import config as cfg
    from forven.exchange import risk

    monkeypatch.setattr(cfg, "get_execution_mode", lambda: "paper")  # skip the exchange margin fetch
    kv_set("daemon_state", {"account_equity": 10_000.0})
    kv_set("forven:settings", {"max_concurrent_positions": 1})
    for sid in ("S1", "S2"):
        _strategy(sid)
    _row("T1", "S1", "long", 1.0, 190.0)
    risk.register("T1", "SOL", "long", "S1", 0.01, 200.0, execution_type="live")

    allowed, _, why = risk.can_open("SOL", "short", "S2", execution_type="live", enforce_risk_caps=False)
    assert allowed, why
    second_coin, _, why = risk.can_open("ETH", "long", "S2", execution_type="live", enforce_risk_caps=False)
    assert "Max concurrent positions" not in why  # slots limit live entries, not a position count
    assert second_coin, why
    same, _, why = risk.can_open("SOL", "long", "S1", execution_type="live", enforce_risk_caps=False)
    assert not same and "already has an open" in why

    kv_set(netting.SETTINGS_KV_KEY, {})
    netting._invalidate_enabled()
    legacy, _, why = risk.can_open("SOL", "short", "S2", execution_type="live", enforce_risk_caps=False)
    assert not legacy  # with the engine off the old rules stand


def test_going_live_is_not_refused_for_sharing_a_coin(ex):
    from forven.exchange import risk

    for sid in ("S1", "S2"):
        _strategy(sid)
    with get_db() as conn:
        assert risk.go_live_refusal(conn, "S2") is None


# --- Forven-run stops -----------------------------------------------------------


def test_the_mark_watcher_closes_a_netted_live_trade_at_its_stop(ex, monkeypatch):
    import forven.mark_watcher as watcher
    import forven.scanner as scanner

    _row("T1", "S1", "long", 1.0, 190.0)
    _row("T2", "S2", "long", 1.0, 150.0)
    _row("T-OLD", "S3", "long", 1.0, 199.0, netted=False)  # its stop rests on the exchange
    calls: list[dict] = []

    def fake_close(strat_id, strat, action, **kwargs):
        calls.append({"sid": strat_id, "id": action.recorded["_row"]["id"], **action.trade})
        _close_row(action.recorded["_row"]["id"])
        return f"LIVE-KERNEL-CLOSE {strat['asset']} {action.trade['exit_reason']}"

    monkeypatch.setattr(scanner, "_kernel_close_live_trade", fake_close)
    watcher.invalidate_armed_cache()
    watcher._live_retry_at.clear()

    assert watcher.check_mark_exits({"SOL": 195.0}) == []  # nothing touched
    out = watcher.check_mark_exits({"SOL": 189.5})
    assert calls == [{"sid": "S1", "id": "T1", "exit_price": 189.5, "exit_reason": "stop_loss"}]
    assert out and "live" in out[0]
    assert watcher.check_mark_exits({"SOL": 189.5}) == []  # closed: not sent again


def test_a_failed_live_stop_close_waits_before_it_is_sent_again(ex, monkeypatch):
    import forven.mark_watcher as watcher
    import forven.scanner as scanner

    _row("T1", "S1", "long", 1.0, 190.0)
    attempts: list[int] = []
    monkeypatch.setattr(
        scanner, "_kernel_close_live_trade",
        lambda *a, **k: attempts.append(1) or "LIVE-KERNEL-CLOSE SOL FAILED — exchange down (held for retry)",
    )
    watcher.invalidate_armed_cache()
    watcher._live_retry_at.clear()
    watcher.check_mark_exits({"SOL": 189.0})
    watcher.check_mark_exits({"SOL": 188.0})
    assert len(attempts) == 1
    watcher._live_retry_at.clear()
    watcher.check_mark_exits({"SOL": 188.0})
    assert len(attempts) == 2


# --- the order chokepoint -------------------------------------------------------


def test_a_live_open_through_the_engine_sends_no_bracket_and_sets_the_disaster_stop(ex, monkeypatch):
    import forven.exchange.hyperliquid as hl
    import forven.exchange.risk as risk
    import forven.scanner as scanner

    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: True)
    monkeypatch.setattr(scanner, "_resolve_trade_vault_address", lambda *_a, **_k: None)
    monkeypatch.setattr(risk, "is_trading_allowed", lambda: (True, "ok"))
    monkeypatch.setattr(hl, "set_leverage", lambda *_a, **_k: {})
    _row("T1", "S1", "long", 1.0, 190.0, netted=False, extra={"netting": False})

    result = scanner._execute_direct(
        action="open", trade_id="T1", strat_id="S1", asset="SOL", direction="long",
        size=1.0, price=200.0, stop_loss=190.0, take_profit=230.0,
    )
    assert result["netting"] is True
    assert ex.orders == [{"kind": "market", "coin": "SOL", "buy": True, "size": 1.0, "stop": None,
                          "target": None, "reduce_only": False}]
    with get_db() as conn:
        sd = json.loads(conn.execute("SELECT signal_data FROM trades WHERE id = 'T1'").fetchone()["signal_data"])
    assert sd["netting"] is True and sd["exchange_stop_requested"] is False
    assert sd["stop_loss_price"] == 190.0  # Forven still knows the level it must enforce
    stop = next(iter(ex.stops.values()))
    assert stop["direction"] == "long" and stop["price"] == pytest.approx(190.0 * 0.995)


def test_a_live_close_through_the_engine_nets_against_the_other_side(ex, monkeypatch):
    import forven.scanner as scanner

    monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: True)
    monkeypatch.setattr(scanner, "_resolve_trade_vault_address", lambda *_a, **_k: None)
    _confirmed_offset()
    ex.positions["SOL"] = 0.0

    action = SimpleNamespace(
        recorded={"_row": {"id": "T-LONG", "asset": "SOL", "direction": "long", "size": 1.0,
                           "entry_price": 200.0, "leverage": 1,
                           "signal_data": json.dumps({"netting": True, "stop_loss_price": 190.0})}},
        trade={"exit_price": 189.0, "exit_reason": "stop_loss"},
    )
    msg = scanner._kernel_close_live_trade("S1", {"asset": "SOL"}, action)
    assert msg == "LIVE-KERNEL-CLOSE SOL stop_loss"
    assert _status("T-LONG") == "CLOSED" and _status("T-SHORT") == "OPEN"
    assert ex.positions["SOL"] == pytest.approx(-1.0)
    stop = next(iter(ex.stops.values()))  # the disaster stop now guards the short that is left
    assert stop["direction"] == "short" and stop["price"] == pytest.approx(215.0 * 1.005)


# --- closes under the exchange minimum ------------------------------------------


def _doge_book(ex) -> None:
    """The 12-03 desk: two probation longs of 174 DOGE netted against bigger shorts."""
    ex.mids["DOGE"] = 0.0552
    ex.min_usd = 10.0
    _row("L1", "S19948", "long", 174.0, 0.05649, coin="DOGE", entry=0.06041)
    _row("L2", "S19975", "long", 174.0, 0.05649, coin="DOGE", entry=0.06041)
    _row("SH", "S9", "short", 930.0, 0.07, coin="DOGE", entry=0.06)
    with get_db() as conn:
        conn.execute("UPDATE trades SET fill_entry_price=entry_price WHERE asset='DOGE'")
    ex.positions["DOGE"] = -582.0


def test_a_close_under_the_minimum_is_carried_not_refused(ex):
    _doge_book(ex)
    first = netting.close_position("DOGE", 174.0, "sell", testnet=True, trade_id="L1")
    assert "error" not in first
    assert first["netting_close_mode"] == "carried" and first["filled_size"] == 174.0
    assert first["exit_price"] == pytest.approx(0.0552)
    assert not ex.orders and ex.positions["DOGE"] == pytest.approx(-582.0)
    assert netting.carry("DOGE") == pytest.approx(174.0)
    _close_row("L1")
    _settle()
    out = netting.sweep()
    assert out["mismatched"] == []  # books + carry match the exchange
    assert next(iter(ex.stops.values()))["size"] == pytest.approx(582.0)

    # The second slice takes the carry past $10: one order sends both.
    second = netting.close_position("DOGE", 174.0, "sell", testnet=True, trade_id="L2")
    assert second["netting_close_mode"] == "carry_sent" and second["filled_size"] == 174.0
    assert len(ex.orders) == 1 and ex.orders[0]["size"] == pytest.approx(348.0) and not ex.orders[0]["buy"]
    assert ex.positions["DOGE"] == pytest.approx(-930.0)
    assert netting.carry("DOGE") == 0.0
    _close_row("L2")
    _settle()
    assert netting.sweep()["mismatched"] == []


def test_the_sweep_sends_the_carry_once_it_is_worth_the_minimum(ex):
    _doge_book(ex)
    netting.close_position("DOGE", 174.0, "sell", testnet=True, trade_id="L1")
    _close_row("L1")
    _settle()
    netting.sweep()
    assert not ex.orders  # $9.60: still too small
    ex.mids["DOGE"] = 0.06
    _settle()
    out = netting.sweep()
    assert out["carry"]["DOGE"] == "sent" and out["mismatched"] == []
    assert ex.orders[-1]["size"] == pytest.approx(174.0) and ex.positions["DOGE"] == pytest.approx(-756.0)
    assert netting.carry("DOGE") == 0.0


def test_an_exchange_minimum_refusal_falls_back_to_the_carry(ex, monkeypatch):
    # The mid says just over $10 but the venue prices it under and refuses.
    _doge_book(ex)
    ex.mids["DOGE"] = 0.0576  # 174 x 0.0576 = $10.02
    real = ex.market_order

    def strict(asset, side, size, **kw):
        if size * 0.0570 < 10.0:
            raise RuntimeError("HyperLiquid refused the order: Order must have minimum value of $10. asset=1")
        return real(asset, side, size, **kw)

    import forven.exchange.hyperliquid as hl

    monkeypatch.setattr(hl, "market_order", strict)
    result = netting.close_position("DOGE", 174.0, "sell", testnet=True, trade_id="L1")
    assert "error" not in result and result["netting_close_mode"] == "carried"
    assert netting.carry("DOGE") == pytest.approx(174.0)


def test_a_carry_left_alone_on_the_coin_is_flattened_reduce_only(ex):
    ex.mids["DOGE"] = 0.0552
    ex.min_usd = 10.0
    _row("L1", "S1", "long", 174.0, 0.05, coin="DOGE", entry=0.06)
    _row("L2", "S2", "long", 100.0, 0.05, coin="DOGE", entry=0.06)
    with get_db() as conn:
        conn.execute("UPDATE trades SET fill_entry_price=entry_price WHERE asset='DOGE'")
    ex.positions["DOGE"] = 274.0
    # Part of the position, under $10: reduce-only is refused, so it is carried.
    result = netting.close_position("DOGE", 174.0, "sell", testnet=True, trade_id="L1")
    assert result["netting_close_mode"] == "carried" and not ex.orders
    _close_row("L1")
    _close_row("L2")  # the other trade closed some other way; only the carry is left
    ex.positions["DOGE"] = 174.0
    _settle()
    out = netting.sweep()
    assert out["carry"]["DOGE"] == "sent"
    assert ex.orders[-1]["reduce_only"] is True and ex.positions["DOGE"] == pytest.approx(0.0)
    assert netting.carry("DOGE") == 0.0


def test_a_carry_is_forgotten_when_the_coin_is_closed_on_the_exchange(ex):
    _doge_book(ex)
    netting.close_position("DOGE", 174.0, "sell", testnet=True, trade_id="L1")
    for tid in ("L1", "L2", "SH"):
        _close_row(tid)
    ex.positions["DOGE"] = 0.0
    _settle()
    out = netting.sweep()
    assert out["mismatched"] == [] and netting.carry("DOGE") == 0.0


@pytest.mark.parametrize(("positions", "orders"), [
    ({"positions": [{"position": {"coin": "SOL", "szi": "unknown"}}]}, []),
    ({"positions": [{"position": {"coin": "SOL"}}]}, []),
    ({"positions": [{"position": {"szi": "1.5"}}]}, []),
    ({"positions": [None]}, []),
    ({"positions": [], "degraded": True}, []),
    ({"positions": []}, None),
    ({"positions": []}, [{"coin": "SOL"}]),
    ({"positions": []}, [{"oid": 1001}]),
    ({"positions": []}, [{"coin": "SOL", "oid": False}]),
])
def test_unverified_sweeps_cannot_book_a_disaster_exit(
    ex: FakeExchange, monkeypatch: pytest.MonkeyPatch, positions: dict, orders: object,
) -> None:
    from forven.exchange import hyperliquid as hl

    _row("T1", "S1", "long", 2.0, 190.0)
    _row("T2", "S2", "short", 0.5, 215.0)
    ex.positions["SOL"] = 1.5
    netting.sweep()
    stop = netting._tracked_stops()["SOL"]
    assert stop["oid"] in ex.stops
    monkeypatch.setattr(hl, "get_positions", lambda **kwargs: positions)
    monkeypatch.setattr(hl, "get_open_orders", lambda **kwargs: orders)
    failures = []
    for _ in range(netting.MISMATCH_CONFIRM_SWEEPS):
        try:
            netting.sweep()
        except ValueError as error:
            failures.append(str(error))

    assert [_status(t) for t in ("T1", "T2")] == ["OPEN", "OPEN"]
    assert netting._tracked_stops()["SOL"] == stop
    assert netting.mismatches() == {}
    assert not ex.cancelled and not ex.orders
    assert len(failures) == netting.MISMATCH_CONFIRM_SWEEPS


def test_verified_raw_snapshot_preserves_short_size_and_stop_id_alias(
    ex: FakeExchange, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.exchange import hyperliquid as hl

    _row("T1", "S1", "short", 1.5, 215.0)
    ex.positions["SOL"] = -1.5
    netting.sweep()
    stop = netting._tracked_stops()["SOL"]
    snapshot = {
        "raw_positions": ex.get_positions()["positions"],
        "open_orders": [{"coin": "SOL", "orderId": int(stop["oid"]), "reduceOnly": True, "sz": 1.5}],
    }
    monkeypatch.setattr(hl, "get_positions", lambda **kwargs: pytest.fail("unexpected wallet read"))
    monkeypatch.setattr(hl, "get_open_orders", lambda **kwargs: pytest.fail("unexpected open-order read"))
    result = netting.reconcile(snapshot, testnet=True)
    assert result["synced"] is True and result["exchange_open"] == 1
    assert netting._tracked_stops()["SOL"] == stop
    assert not ex.cancelled and not ex.orders


@pytest.mark.parametrize("fault", [
    "missing", "unavailable", "other_order", "other_coin", "missing_coin", "wrong_side",
    "wrong_direction", "missing_price", "malformed_price", "negative_price", "boolean_price",
    "negative_size", "boolean_size", "partial", "overfilled", "duplicate_partial", "invalid_fragment",
    "changed_book", "changed_stop", "wrong_network",
])
def test_missing_stop_does_not_prove_a_complete_exit(ex: FakeExchange, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    from forven.exchange import hyperliquid, risk

    _row("T1", "S1", "long", 2.0, 190.0)
    _row("T2", "S2", "short", 0.5, 215.0)
    ex.positions["SOL"] = 1.5
    netting.sweep()
    oid = next(iter(ex.stops))
    tracked = netting._tracked_stops()["SOL"]
    ex.fire_stop(oid)
    [fill] = ex.fills
    receipt = {**fill, "side": "A", "dir": "Close Long", "tid": 1}
    half = {**receipt, "sz": "0.75"}
    invalid = {
        "missing": [],
        "other_order": [{**receipt, "oid": 12345678}],
        "other_coin": [{**receipt, "coin": "ETH"}],
        "missing_coin": [{**receipt, "coin": None}],
        "wrong_side": [{**receipt, "side": "B"}],
        "wrong_direction": [{**receipt, "dir": "Open Short"}],
        "missing_price": [{**receipt, "px": None}],
        "malformed_price": [{**receipt, "px": "nan"}],
        "negative_price": [{**receipt, "px": "-5.0"}],
        "boolean_price": [{**receipt, "px": True}],
        "negative_size": [{**receipt, "sz": "-1.5"}],
        "boolean_size": [{**receipt, "sz": True}],
        "partial": [half],
        "overfilled": [{**receipt, "sz": "2.5"}],
        "duplicate_partial": [half, dict(half)],
        "invalid_fragment": [receipt, {**receipt, "tid": 2, "px": "NaN"}],
    }
    releases: list[str] = []
    monkeypatch.setattr(risk, "release", releases.append)

    def read_fills(*, testnet: bool) -> list[dict]:
        if fault == "unavailable":
            raise TimeoutError("fill history unavailable")
        if fault == "changed_book":
            with get_db() as conn:
                conn.execute("UPDATE trades SET size=3.5 WHERE id='T1'")
        if fault == "changed_stop":
            with get_db() as conn:
                conn.execute("UPDATE live_netting_stops SET oid='999999' WHERE coin='SOL'")
        return invalid.get(fault, [receipt])

    monkeypatch.setattr(hyperliquid, "get_user_fills", read_fills)
    for _ in range(netting.MISMATCH_CONFIRM_SWEEPS):
        out = netting.sweep(testnet=fault != "wrong_network")
    assert [_status(t) for t in ("T1", "T2")] == ["OPEN", "OPEN"]
    assert out["confirmed"] == ["SOL"] and out["disaster_fired"] == []
    assert not releases and not ex.orders and not ex.cancelled
    assert netting.coin_block_reason("SOL")
    assert "fill" in netting.mismatches()["SOL"]["note"].lower()
    assert [a["event"] for a in ex.alerts] == ["live_netting_mismatch"]
    saved = netting._tracked_stops()["SOL"]
    assert saved == ({**tracked, "oid": "999999"} if fault == "changed_stop" else tracked)


@pytest.mark.parametrize("direction,side", [("long", "A"), ("short", "B")])
def test_late_stop_receipts_close_once_at_actual_weighted_price(
    ex: FakeExchange, monkeypatch: pytest.MonkeyPatch, direction: str, side: str,
) -> None:
    from forven.exchange import risk

    _row("T1", "S1", direction, 1.0, 190.0 if direction == "long" else 215.0)
    _row("T2", "S2", direction, 0.5, 195.0 if direction == "long" else 210.0)
    ex.positions["SOL"] = 1.5 if direction == "long" else -1.5
    netting.sweep()
    oid = next(iter(ex.stops))
    ex.fire_stop(oid)
    fill = ex.fills.pop()
    releases: list[str] = []
    monkeypatch.setattr(risk, "release", releases.append)
    for _ in range(netting.MISMATCH_CONFIRM_SWEEPS):
        out = netting.sweep()
    assert out["confirmed"] == ["SOL"] and out["disaster_fired"] == []
    assert not releases
    ex.fills = [
        {**fill, "side": side, "tid": 7, "px": "179.25", "sz": "0.50"},
        {**fill, "side": side, "tid": 8, "px": "182.25", "sz": "1"},
    ]
    assert netting.sweep()["disaster_fired"] == ["SOL"]
    assert netting.sweep().get("disaster_fired", []) == []
    assert [_status(t) for t in ("T1", "T2")] == ["CLOSED", "CLOSED"]
    with get_db() as conn:
        assert [r[0] for r in conn.execute("SELECT exit_price FROM trades ORDER BY id")] == [181.25, 181.25]
    assert sorted(releases) == ["T1", "T2"]
    assert not netting._tracked_stops() and netting.coin_block_reason("SOL") is None
    assert not ex.orders and not ex.cancelled
    assert [a["event"] for a in ex.alerts] == [
        "live_netting_mismatch", "trade_closed", "trade_closed", "live_netting_disaster_stop_fired",
    ]


@pytest.mark.parametrize("change", ["wallet", "wallet_during_read", "wallet_during_placement", "network", "legacy", "stale"])
def test_stop_scope_is_bound_at_submission_and_never_reconstructed(
    ex: FakeExchange, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from forven.exchange import hyperliquid

    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 1.0
    wallet = "0x" + "1" * 40
    other = "0x" + "2" * 40

    def switch() -> None:
        monkeypatch.setattr(hyperliquid, "_configured_main_wallet", lambda: other)

    def changed_placement(*args: object, **kwargs: object) -> dict:
        result = ex.place_protective_stop(*args, **kwargs)
        switch()
        return result

    def changed_read(*, testnet: bool) -> list[dict]:
        result = ex.get_user_fills(testnet=testnet)
        switch()
        return result

    if change == "wallet_during_placement":
        monkeypatch.setattr(hyperliquid, "place_protective_stop", changed_placement)
    netting.sweep()
    oid = next(iter(ex.stops))
    tracked = netting._tracked_stops()["SOL"]
    if change == "wallet":
        switch()
    elif change == "network":
        monkeypatch.setattr(hyperliquid, "resolve_configured_testnet", lambda default_testnet=True: False)
    elif change == "wallet_during_read":
        monkeypatch.setattr(hyperliquid, "get_user_fills", changed_read)
    elif change == "legacy":
        with get_db() as conn:
            conn.execute("DELETE FROM kv WHERE key = 'forven:live_netting:stop:SOL'")
    elif change == "stale":
        with get_db() as conn:
            conn.execute("UPDATE live_netting_stops SET placed_at='2020-01-01T00:00:00Z' WHERE coin='SOL'")
    ex.fire_stop(oid)
    for _ in range(netting.MISMATCH_CONFIRM_SWEEPS):
        out = netting.sweep()
    assert out["confirmed"] == ["SOL"] and not out["disaster_fired"]
    assert _status("T1") == "OPEN" and netting.coin_block_reason("SOL")
    assert netting._tracked_stops()["SOL"]["oid"] == tracked["oid"]
    assert not ex.orders and not ex.cancelled
    if change in {"wallet", "network", "wallet_during_read"}:
        with pytest.raises(ValueError, match="wallet|network"):
            netting.resolve_mismatch("SOL", "close_books")
        assert _status("T1") == "OPEN" and netting.coin_block_reason("SOL")
        monkeypatch.setattr(hyperliquid, "resolve_configured_testnet", lambda default_testnet=True: True)
        monkeypatch.setattr(hyperliquid, "_configured_main_wallet", lambda: wallet)
        monkeypatch.setattr(hyperliquid, "get_user_fills", ex.get_user_fills)
        assert netting.sweep()["disaster_fired"] == ["SOL"]
    elif change == "legacy":
        # A missing scope cannot authorize automatic settlement or a new
        # market order. The operator may explicitly reconcile a flat wallet.
        with pytest.raises(ValueError, match="fill|stop"):
            netting.resolve_mismatch("SOL", "trade_to_books")
        ex.positions["SOL"] = 0.25
        with pytest.raises(ValueError, match="still holds"):
            netting.resolve_mismatch("SOL", "close_books")
        ex.positions["SOL"] = 0
        assert netting.resolve_mismatch("SOL", "close_books")["closed_trades"] == ["T1"]
        with get_db() as conn:
            row = conn.execute("SELECT exit_price,signal_data FROM trades WHERE id='T1'").fetchone()
        assert row["exit_price"] == ex.mids["SOL"]
        assert json.loads(row["signal_data"])["netting_operator_close"] is True
        assert not ex.orders and not ex.cancelled


def test_stop_receipt_rolls_back_the_entire_book_and_side_effects(
    ex: FakeExchange, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import db
    from forven.exchange import risk

    _row("T1", "S1", "long", 1.0, 190.0)
    _row("T2", "S2", "long", 0.5, 195.0)
    _row("T3", "S3", "long", 2.0, 185.0)
    with get_db() as conn:
        conn.execute("UPDATE trades SET source='bot:alpha' WHERE id='T1'")
        conn.execute("UPDATE trades SET book='named', source='bot:beta' WHERE id='T3'")
    ex.positions["SOL"] = 1.5
    netting.sweep()
    oid = next(iter(ex.stops))
    tracked = netting._tracked_stops()["SOL"]
    ex.fire_stop(oid)
    releases: list[str] = []
    ledgers: list[tuple[str, str, str]] = []
    monkeypatch.setattr(risk, "release", releases.append)
    monkeypatch.setattr(db, "reconcile_bot_realized_pnl", lambda bot: ledgers.append((bot, _status("T1"), _status("T2"))))
    with get_db() as conn:
        conn.execute("""CREATE TRIGGER fail_partial BEFORE UPDATE OF status ON trades
                        WHEN (SELECT COUNT(*) FROM trades WHERE status='CLOSED') > 0
                        BEGIN SELECT RAISE(ABORT, 'second write failed'); END""")
    for _ in range(netting.MISMATCH_CONFIRM_SWEEPS):
        out = netting.sweep()
    assert out["confirmed"] == ["SOL"] and not out["disaster_fired"]
    assert [_status(t) for t in ("T1", "T2", "T3")] == ["OPEN"] * 3
    assert not releases and not ledgers and netting.coin_block_reason("SOL")
    assert [a["event"] for a in ex.alerts] == ["live_netting_mismatch"]
    assert netting._tracked_stops()["SOL"] == tracked
    with get_db() as conn:
        conn.execute("DROP TRIGGER fail_partial")
    assert netting.sweep()["disaster_fired"] == ["SOL"]
    assert [_status(t) for t in ("T1", "T2", "T3")] == ["CLOSED", "CLOSED", "OPEN"]
    assert sorted(releases) == ["T1", "T2"]
    assert ledgers == [("alpha", "CLOSED", "CLOSED")]
    assert not ex.orders and not ex.cancelled
    assert [a["event"] for a in ex.alerts].count("trade_closed") == 2


def test_a_missing_stop_blocks_reentry_before_second_sweep(ex: FakeExchange) -> None:
    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 1.0
    netting.sweep()
    ex.fire_stop(next(iter(ex.stops)))
    ex.fills.clear()
    assert netting.sweep()["mismatched"] == ["SOL"]
    result = netting.market_order("SOL", "long", 1.0, testnet=True)
    assert "entry skipped" in result["error"] and not ex.orders
    assert netting.sweep()["confirmed"] == ["SOL"]


def test_mark_exit_cannot_invent_a_fill_while_disaster_evidence_is_missing(ex: FakeExchange) -> None:
    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 1.0
    netting.sweep()
    ex.fire_stop(next(iter(ex.stops)))
    receipt = ex.fills.pop()
    for _ in range(netting.MISMATCH_CONFIRM_SWEEPS):
        netting.sweep()
    result = netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T1")
    assert netting.is_hold(result.get("error")) and not result.get("filled_size")
    assert _status("T1") == "OPEN" and not ex.orders
    # A refused close must not postpone reconciliation of a later real fill.
    ex.fills.append(receipt)
    assert netting.sweep()["disaster_fired"] == ["SOL"]
    assert _status("T1") == "CLOSED" and not ex.orders


def test_missing_stop_still_permits_a_real_risk_reduction(ex: FakeExchange) -> None:
    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 1.0
    netting.sweep()
    ex.stops.clear()
    ex.positions["SOL"] = 0.5
    for _ in range(netting.MISMATCH_CONFIRM_SWEEPS):
        netting.sweep()
    result = netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T1")
    assert result["filled_size"] == 0.5 and result["netting_close_mode"] == "reduce_available"
    assert len(ex.orders) == 1 and ex.orders[0]["reduce_only"] and ex.positions["SOL"] == 0


@pytest.mark.parametrize("source", ["sweep", "refresh", "operator"])
def test_a_different_account_cannot_cancel_or_reissue_the_original_stop(
    ex: FakeExchange, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    from forven.exchange import hyperliquid

    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 1.0
    netting.sweep()
    tracked = netting._tracked_stops()["SOL"]
    resting = ex.stops.pop(tracked["oid"])
    monkeypatch.setattr(hyperliquid, "_configured_main_wallet", lambda: "0x" + "2" * 40)
    if source == "sweep":
        netting.sweep()
        assert netting.coin_block_reason("SOL")
    elif source == "operator":
        ex.positions["SOL"] = 0.25
        with pytest.raises(ValueError, match="wallet|network"):
            netting.resolve_mismatch("SOL", "trade_to_books")
    else:
        netting.refresh_disaster_stop("SOL", testnet=True, open_order_ids={})
    assert not ex.cancelled and not ex.stops and not ex.orders
    assert netting._tracked_stops()["SOL"] == tracked and _status("T1") == "OPEN"
    ex.positions["SOL"] = 1.0
    ex.stops[tracked["oid"]] = resting
    monkeypatch.setattr(hyperliquid, "_configured_main_wallet", lambda: "0x" + "1" * 40)
    assert netting.sweep()["stops"] == {"SOL": "kept"}
    assert netting.coin_block_reason("SOL") is None


@pytest.mark.parametrize("flag", ["pending_open_reconcile", "pending_close_reconcile", "fill_persistence_failed"])
def test_a_stop_fill_cannot_discard_a_competing_unconfirmed_order(ex: FakeExchange, flag: str) -> None:
    _row("T1", "S1", "long", 1.0, 190.0, extra={flag: True})
    ex.positions["SOL"] = 1.0
    netting.sweep()
    oid = next(iter(ex.stops))
    ex.fire_stop(oid)
    for _ in range(netting.MISMATCH_CONFIRM_SWEEPS):
        out = netting.sweep()
    assert out["confirmed"] == ["SOL"] and not out["disaster_fired"]
    [row] = netting.open_rows("SOL")
    assert row["signal_data"][flag] is True and netting._tracked_stops()["SOL"]["oid"] == oid


@pytest.mark.parametrize("state", ["missing", "malformed", "replaced", "stale"])
def test_stale_pending_cleanup_only_releases_the_same_expired_attempt(ex: FakeExchange, state: str) -> None:
    from forven.trade_state import mark_trade_pending_close_reconcile

    extra = {"pending_close_reconcile": True}
    if state != "missing":
        extra["pending_close_reconcile_at"] = "bad-date" if state == "malformed" else "2020-01-01T00:00:00Z"
    _row("T1", "S1", "long", 1.0, 190.0, extra=extra)
    rows = netting.open_rows("SOL")
    if state == "replaced":
        mark_trade_pending_close_reconcile("T1", close_reason="new request", extra_signal_data={"receipt": "new"})
    netting._clear_stale_pending_closes(rows)
    [row] = netting.open_rows("SOL")
    assert row["signal_data"]["pending_close_reconcile"] is (state != "stale")
    if state == "replaced":
        assert row["signal_data"]["receipt"] == "new"


@pytest.mark.parametrize("action", ["entry", "exit"])
def test_wrong_account_cannot_reuse_a_tracked_order_between_sweeps(
    ex: FakeExchange, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    from forven.exchange import hyperliquid

    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 1.0
    netting.sweep()
    monkeypatch.setattr(hyperliquid, "_configured_main_wallet", lambda: "0x" + "2" * 40)
    if action == "entry":
        result = netting.market_order("SOL", "buy", 1.0, testnet=True)
    else:
        result = netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T1")
    assert "wallet" in result["error"] and not ex.orders and not ex.cancelled
    assert _status("T1") == "OPEN"
    monkeypatch.setattr(hyperliquid, "_configured_main_wallet", lambda: "0x" + "1" * 40)
    assert netting.close_position("SOL", 1.0, "sell", testnet=True, trade_id="T1")["filled_size"] == 1.0
    assert len(ex.orders) == 1 and ex.orders[0]["reduce_only"]


def test_an_unrelated_named_wallet_does_not_detach_a_master_stop(
    ex: FakeExchange, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.exchange import books

    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 1.0
    netting.sweep()
    monkeypatch.setattr(books, "active_book_addresses", lambda: [("main", None), ("bot", "0x" + "2" * 40)])
    ex.fire_stop(next(iter(ex.stops)))
    for _ in range(netting.MISMATCH_CONFIRM_SWEEPS):
        out = netting.sweep()
    assert out["disaster_fired"] == ["SOL"] and _status("T1") == "CLOSED"


@pytest.mark.parametrize("change", ["dust", "position", "stop", "unavailable", "claim"])
def test_late_receipt_must_still_match_the_active_wallet_before_booking(
    ex: FakeExchange, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from forven.exchange import hyperliquid

    _row("T1", "S1", "long", 1.0, 190.0)
    ex.positions["SOL"] = 1.0
    netting.sweep()
    oid = next(iter(ex.stops))
    stop = dict(ex.stops[oid])
    ex.fire_stop(oid)
    if change == "dust":
        ex.positions["SOL"] = 1e-10
    if change == "claim":
        assert netting._claim_close("T1") is None

    def history(*, testnet: bool) -> list[dict]:
        if change == "position":
            ex.positions["SOL"] = 0.5
        if change == "stop":
            ex.stops[oid] = stop
        if change == "unavailable":
            monkeypatch.setattr(hyperliquid, "get_positions", lambda **kwargs: None)
        return ex.get_user_fills(testnet=testnet)

    monkeypatch.setattr(hyperliquid, "get_user_fills", history)
    for _ in range(netting.MISMATCH_CONFIRM_SWEEPS):
        out = netting.sweep()
    assert out["confirmed"] == ["SOL"] and not out["disaster_fired"]
    assert _status("T1") == "OPEN" and netting._tracked_stops()["SOL"]["oid"] == oid
    assert not ex.orders and not ex.cancelled


def test_live_mark_checks_precede_paper_work(ex: FakeExchange) -> None:
    from forven import mark_watcher

    _row("P1", "S1", "long", 1.0, 192.0)
    _row("T2", "S2", "long", 1.0, 190.0)
    with get_db() as conn:
        conn.execute("UPDATE trades SET execution_type='paper' WHERE id='P1'")
    items = mark_watcher._load_armed_trades(paper=True, live=True)
    assert [item["trade"]["id"] for item in items] == ["T2", "P1"]


def test_stop_preserves_actual_final_fill_time_separate_from_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.exchange import hyperliquid

    stop = {"direction": "short", "coin": "SOL", "oid": "1", "size": 2, "placed_at": "2026-01-01T00:00:00Z"}
    fills = [
        {"coin": "SOL", "oid": 1, "px": px, "sz": 1, "tid": i, "time": 1767225600000 + i * 1000}
        for i, px in ((2, 10), (1, 20))
    ]
    monkeypatch.setattr(hyperliquid, "get_user_fills", lambda **kw: fills)
    assert netting._stop_fill(stop, True) == (15.0, "2026-01-01T00:00:02+00:00")
    fills[1].pop("time")
    assert netting._stop_fill(stop, True) == (15.0, None)


def test_slot_history_excludes_other_market_paper_failed_and_merges_overlaps(ex) -> None:
    from forven.db import kv_get

    _strategy("S1")
    _strategy("S2")
    # S1 has two overlapping home-market intervals (merged to 1), one off-market
    # paper trade (excluded), and one FAILED live trade (excluded). S2 has a live
    # fill on ETH (retained because all live exposure counts).
    _history("S1", 100, 0.1)
    _history("S1", 80, 0.1)
    _history("S1", 99, 0.1)
    _history("S1", 95, 0.1)
    _history("S2", 98, 0.1)
    with get_db() as conn:
        conn.execute("UPDATE trades SET asset='ETH' WHERE id='H-S1-99'")
        conn.execute("UPDATE trades SET execution_type='live', status='FAILED' WHERE id='H-S1-95'")
        conn.execute("UPDATE trades SET execution_type='live', asset='ETH' WHERE id='H-S2-98'")
    kv_set("daemon_state", {"account_equity": 10000.0})
    plan = netting.slot_state(10000, refresh=True)
    saved = kv_get(netting.SLOTS_KV_KEY)
    status = netting.status()
    assert status["slots"]["history_review"] == {
        "intervals": 2, "live_intervals": 1, "other_market_paper": 0, "without_other_markets": 3,
    }
    assert status["slots"]["slots"] == plan["slots"] == 3  # 2 concurrent + 1 spare
    assert status["slots"]["slot_usd"] == pytest.approx(10000 / 3)
    assert kv_get(netting.SLOTS_KV_KEY) == saved
    assert "history_review" not in plan
    assert not ex.orders


def test_slots_budget_probation_strategies_at_full_size(ex) -> None:
    for sid in ("S1", "S2", "S3", "S4"):
        _strategy(sid)
        _probation(sid, 25.0)
        _history(sid, 100, 0.1)

    # All 4 overlap: budgeted at full size (4 + 1 spare = 5 slots), NOT 4 * 0.25 + 1 = 2,
    # so 25% probation genuinely stays a quarter-size slice ($500) instead of inflating.
    plan = netting.slot_state(10_000, refresh=True)
    assert (plan["slots_wanted"], plan["slots"]) == (5, 5)
    assert plan["slot_usd"] == pytest.approx(2_000.0)
    assert plan["smallest_size_pct"] == 25.0


def test_slot_review_is_optional_and_never_applied_to_orders(ex, monkeypatch) -> None:
    from forven import netting_shadow

    _strategy("S1")
    _history("S1", 100, 0.1)
    kv_set("daemon_state", {"account_equity": 10000.0})
    reads = []

    def failed(plan: dict) -> None:
        reads.append(plan["slots"])
        raise ValueError("missing history")

    monkeypatch.setattr(netting_shadow, "slot_history_review", failed)
    assert netting.slot_admission("S1", 10000)[0]
    assert reads == []
    status = netting.status()
    assert reads == [2] and not status.get("error")
    assert status["slots"]["slots"] == 2 and not ex.orders


def test_review_returns_none_without_eligible_history(ex) -> None:
    from forven.netting_shadow import slot_history_review

    _strategy("S1")
    _history("S1", 100, 0.1)
    with get_db() as conn:
        conn.execute("UPDATE trades SET asset='XRP'")
    plan = netting.slot_state(10000, refresh=True)
    assert plan["slots_wanted"] == 1
    assert slot_history_review(plan) is None
    assert slot_history_review({**plan, "slots_wanted": 8}) is None
    assert slot_history_review({}) is None


def test_status_separates_scanner_holds_from_slot_capacity_and_orders(ex: FakeExchange) -> None:
    _strategy("S1")
    _strategy("S2")
    _strategy("S3")
    _strategy("P1", "paper")
    _row("T2", "S2", "long", 1.0, 190.0)
    kv_set("daemon_state", {"account_equity": 10000.0})
    when = netting._iso()
    changed = "Execution differs from its promotion backtest: engine changed; revalidation required"
    diagnostics = {
        sid: {"strategy_id": sid, "execution_decision": "manage_existing_only", "blocked_reason": changed}
        for sid in ("S1", "S2", "S3", "P1")
    }
    diagnostics["S1"]["blocked_reason"] = "Private details of a different hold"
    diagnostics["S3"]["execution_decision"] = "kernel_managed"
    kv_set("scanner_state", {
        "requested_execution": True, "last_execution_scan": when, "last_scan": when, "diagnostics": diagnostics,
    })
    before = netting.slot_admission("S1", 10000)
    status = netting.status()
    assert status["entry_holds"] == {
        "cohort_size": 3, "scanned_at": when, "stale": False,
        "strategies": [
            {"strategy_id": "S2", "has_position": True, "engine_changed": True},
            {"strategy_id": "S1", "has_position": False, "engine_changed": False},
        ],
    }
    assert status["slots"]["in_use"] == 1 and netting.slot_admission("S1", 10000) == before
    assert "Private details" not in json.dumps(status)
    assert not ex.orders and _status("T2") == "OPEN"


def test_entry_hold_report_is_historical_and_handles_missing_balance(ex: FakeExchange) -> None:
    _strategy("S1")
    when = (netting._now() - timedelta(minutes=21)).isoformat()
    state = {
        "requested_execution": True, "last_execution_scan": when, "last_scan": when,
        "diagnostics": {"S1": {"strategy_id": "S1", "execution_decision": "manage_existing_only"}},
    }
    kv_set("scanner_state", state)
    assert netting.status()["entry_holds"]["stale"] is True
    from forven.strategies.sizing import LIVE_PROTECTIVE_STOP_HOLD

    state["diagnostics"]["S1"]["blocked_reason"] = LIVE_PROTECTIVE_STOP_HOLD
    kv_set("scanner_state", state)
    assert netting.status()["entry_holds"]["strategies"] == [
        {"strategy_id": "S1", "has_position": False, "engine_changed": False, "protective_stop_missing": True},
    ]
    for change in (
        {"requested_execution": False}, {"last_scan": netting._iso()}, {"diagnostics": []},
        {"diagnostics": {"S1": {"strategy_id": "other", "execution_decision": "manage_existing_only"}}},
        {"last_scan": "bad", "last_execution_scan": "bad"},
        {"last_scan": "2999-01-01", "last_execution_scan": "2999-01-01"},
    ):
        kv_set("scanner_state", {**state, **change})
        status = netting.status()
        assert not status.get("entry_holds") and not status.get("error")
    assert not ex.orders


@pytest.mark.parametrize(
    "result",
    [
        {"status": "ok", "entry_price": 100},
        {"fill_price_unknown": True},
        {"filled_size": None},
        {"filled_size": True},
        {"filled_size": 1.1},
        TimeoutError("lost"),
    ],
)
def test_unknown_carry_fill_persists_and_never_retries(
    ex, monkeypatch: pytest.MonkeyPatch, result: object
) -> None:
    from unittest.mock import Mock

    from forven.db import get_db_best_effort
    from forven.portfolio.guards import entry_hold

    netting._set_carry("SOL", 1.0)
    send = Mock(side_effect=result) if isinstance(result, Exception) else Mock(return_value=result)
    monkeypatch.setattr("forven.exchange.hyperliquid.market_order", send)
    netting._settle_carry("SOL", [{"trade_id": "T1"}], 2.0, True)
    assert netting.carry("SOL") == 1.0
    netting._schema_ready[0] = False
    assert netting._settle_carry("SOL", [{"trade_id": "T1"}], 2.0, True) == "pending reconciliation"
    assert netting.coin_block_reason("SOL") and entry_hold(get_db_best_effort) == "carry_pending"
    send.assert_called_once()


def test_partial_carry_fill_releases_only_executed_quantity(ex, monkeypatch: pytest.MonkeyPatch) -> None:
    netting._set_carry("SOL", -1.0)
    monkeypatch.setattr("forven.exchange.hyperliquid.market_order", lambda *a, **kw: {"filled_size": 0.4})
    assert netting._settle_carry("SOL", [{"trade_id": "T1"}], -2.0, True) == "sent"
    assert netting.carry("SOL") == pytest.approx(-0.6)
    assert not netting._carry_pending("SOL")


@pytest.mark.parametrize("legacy", [False, True], ids=["current", "before_upgrade"])
def test_carry_lost_response_recovery_requires_distinct_fill_and_terminal_identity(
    ex: FakeExchange,
    monkeypatch: pytest.MonkeyPatch,
    legacy: bool,
) -> None:
    from forven.portfolio.carry import CarryReceipt
    from forven.portfolio.execution import Fill
    from forven.portfolio.guards import entry_hold
    from forven.db import get_db_best_effort

    netting._set_carry("SOL", 1.0)
    assert entry_hold(get_db_best_effort) == "carry_unpriced"
    ex.positions["SOL"] = 2.0
    if legacy:
        # Old pending orders have an account and client ID even though carry
        # itself has no owner. Only their matched receipt can bind the residual.
        from forven.exchange.hyperliquid import _build_order_cloids

        request = "netting-carry:SOL:1700000000000000000"
        client = str(_build_order_cloids(request, ["entry"])["entry"])
        with get_db() as conn:
            conn.execute("DELETE FROM live_netting_carry_owner WHERE coin='SOL'")
            conn.execute(
                """INSERT INTO live_netting_carry_pending
                   (coin,request_id,before_units,order_units,testnet,started_at,held_before,account,client_id)
                   VALUES ('SOL',?,1,1,1,?,2,?,?)""",
                (request, netting._iso(), netting._stop_account(True), client),
            )
    else:
        request = netting._claim_carry("SOL", 1.0, 1.0, True, held=2.0)
    with get_db() as conn:
        pending = dict(conn.execute("SELECT * FROM live_netting_carry_pending").fetchone())
    start = int(datetime.fromisoformat(pending["started_at"]).timestamp() * 1000)
    execution = Fill(
        fill_id="execution", at_ms=start + 1, received_ms=start + 2, price=200, units=".4", fee_usd=".02"
    )
    evidence = CarryReceipt(
        asset="SOL",
        request_id=request,
        client_id=pending["client_id"],
        account=pending["account"],
        venue_id="order",
        side="sell",
        testnet=True,
        status="cancelled",
        cumulative_units=".4",
        fills=(execution,),
        terminal_ms=start + 2,
        observed_ms=start + 4,
        signed_position="1.6",
    )
    with pytest.raises(ValueError, match="carry_position_mismatch"):
        netting.reconcile_carry_receipt(evidence)
    ex.positions["SOL"] = 1.6
    for change in (
        {"client_id": "other"},
        {"fills": (execution, execution)},
        {"cumulative_units": 1},
        {"testnet": False},
        {"status": "filled"},
        {"observed_ms": start},
        {"account": "wrong"},
        {"side": "buy"},
        {"request_id": "other"},
    ):
        with pytest.raises(ValueError, match="carry_"):
            netting.reconcile_carry_receipt(evidence.model_copy(update=change))
        assert netting._carry_pending("SOL") and netting.carry("SOL") == 1
    assert netting.reconcile_carry_receipt(evidence) == pytest.approx(0.6)
    netting._schema_ready[0] = False
    assert netting.reconcile_carry_receipt(evidence) == pytest.approx(0.6)
    assert not netting._carry_pending("SOL") and netting.carry("SOL") == pytest.approx(0.6)
    with get_db() as conn:
        assert conn.execute("SELECT account FROM live_netting_carry_owner WHERE coin='SOL'").fetchone()[0] == evidence.account
    with pytest.raises(ValueError, match="carry_receipt_changed"):
        netting.reconcile_carry_receipt(evidence.model_copy(update={"venue_id": "another"}))
    assert not ex.orders


def test_flat_wallet_does_not_clear_unknown_carry(ex: FakeExchange) -> None:
    netting._set_carry("SOL", 1.0)
    assert netting._claim_carry("SOL", 1.0, 1.0, True, held=1.0, reduce_only=True)
    for _ in range(3):
        report = netting.sweep()
        assert report["carry"]["SOL"] == "pending reconciliation"
        assert netting.carry("SOL") == 1 and netting._carry_pending("SOL")
    with pytest.raises(ValueError, match="Carry settlement"):
        netting.resolve_mismatch("SOL", "trade_to_books")
    assert not ex.orders


def test_mainnet_verified_leg_may_cross_zero_but_unmatched_close_cannot(
    ex: FakeExchange,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.exchange import hyperliquid as hl

    monkeypatch.setattr(hl, "resolve_configured_testnet", lambda default_testnet=True: False)
    _row("real", "S1", "long", 1.0, 190.0)
    _row("hedge", "S2", "short", 1.0, 210.0)
    for tid, units in [(None, 1.0), ("other", 1.0), ("real", 2.0), ("hedge", 1.0), ("real", 1.0)]:
        refusal = netting.close_position("SOL", units, "sell", trade_id=tid, testnet=False)
        assert refusal.get("error") and not ex.orders
    with get_db() as conn:
        conn.execute("UPDATE trades SET fill_entry_price=200")

    def send(asset: str, side: str, size: float, **options: object) -> dict:
        maintenance = options.pop("maintenance")
        assert options.pop("close_lot") == ("real", 1.0)
        assert maintenance.matches(
            asset, side, size, False, options["idempotency_key"], hl._configured_main_wallet()
        )
        return ex.market_order(asset, side, size, **options)

    monkeypatch.setattr(hl, "market_order", send)
    result = netting.close_position("SOL", 1.0, "sell", trade_id="real", testnet=False)
    assert result["netting_close_mode"] == "through_zero" and len(ex.orders) == 1
    assert ex.positions["SOL"] == -1


def test_mainnet_shared_position_delta_never_substitutes_for_a_fill(
    ex: FakeExchange,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.exchange import hyperliquid as hl
    from forven.execution_results import parse_open_receipt

    def no_receipt(*args: object, **kwargs: object) -> dict:
        ex.positions["SOL"] = 2.0
        return {"mid": 200, "entry_price": 204, "fill_price_unknown": True}

    monkeypatch.setattr(hl, "market_order", no_receipt)
    result = netting.market_order("SOL", "long", 2.0, testnet=False)
    assert not parse_open_receipt(result, 2.0, netting=True) and result["fill_price_unknown"]
    assert "netting_fill_price_estimated" not in result

@pytest.mark.parametrize(
    "fault,issue",
    [
        ("clean", None),
        ("price", "protection_unknown"),
        ("book", "protection_unknown"),
        ("size", "protection_unknown"),
        ("direction", "protection_unknown"),
        ("wallet", "netting_scope_unknown"),
        ("resting", "protection_unknown"),
        ("venue", "position_mismatch"),
        ("network", "netting_scope_unknown"),
        ("mismatch", "position_mismatch"),
        ("watcher", "watcher_stale"),
        ("stale", "reconciliation_stale"),
        ("order_size", "protection_unknown"),
        ("order_side", "protection_unknown"),
        ("reduce_only", "protection_unknown"),
        ("trigger", "protection_unknown"),
        ("take_profit", "protection_unknown"),
    ],
)
def test_shared_protection_is_scoped_to_master(ex: FakeExchange, fault: str, issue: str | None) -> None:
    import time

    from forven.db import get_db_best_effort, kv_get
    from forven.portfolio import book, guards
    from tests.test_portfolio_observation import state

    now = time.time()
    account = netting._stop_account(True)
    assert account
    snapshot = state(now)
    snapshot.update(last_mark_check_at=now if fault != "watcher" else now - 3600, last_prices={"SOL": 200})
    kv_set("daemon_state", snapshot)
    _row("M", "S1", "long", 2, 190, extra={"netting_account": account, "effective_stop_price": 195})
    _row("D", "S2", "short", 1, 206, netted=False)
    with get_db() as conn:
        conn.execute("UPDATE trades SET book='short' WHERE id='D'")
        conn.execute("UPDATE trades SET fill_entry_price=200")
    ex.positions["SOL"] = 2
    netting.sweep()
    assert guards.entry_hold(get_db_best_effort) == (
        "watcher_stale" if fault == "watcher" else "protection_unknown"
    )
    orders = ex.get_open_orders()
    orders[0].update(
        {
            "order_size": {"sz": 1},
            "order_side": {"side": "B"},
            "reduce_only": {"reduceOnly": False},
            "trigger": {"triggerPx": "999"},
            "take_profit": {"tpsl": "tp"},
        }.get(fault, {})
    )
    netting.sweep(open_orders=orders)
    sweep = kv_get(netting.SWEEP_KV_KEY)
    if fault == "resting":
        sweep["resting_stops"] = {}
    if fault == "wallet":
        sweep["account"] = "other"
    if fault == "network":
        sweep["network"] = "mainnet"
    if fault == "stale":
        sweep["at"] = now - 7200
    if fault == "venue":
        sweep["positions"]["SOL"] = 1
    kv_set(netting.SWEEP_KV_KEY, sweep)
    if fault == "mismatch":
        netting._record_mismatch("ETH", 1, 0)
    if fault in ("price", "book", "size", "direction"):
        key = netting._stop_receipt_key("SOL")
        receipt = kv_get(key)
        receipt[fault] = {"price": 201, "book": "other", "size": 1, "direction": "short"}[fault]
        kv_set(key, receipt)
        if fault in {"size", "direction"}:
            with get_db() as conn:
                conn.execute(f"UPDATE live_netting_stops SET {fault}=? WHERE coin='SOL'", (receipt[fault],))
    assert guards.entry_hold(get_db_best_effort) == issue
    with get_db() as conn:
        view = book.read(conn)
    asset = next(row for row in view["assets"] if row["asset"] == "SOL")
    assert asset["main_units"] == "2" and asset["signed_units"] == "1"
    assert view["budget"]["open_usd"] == "16"
    if fault == "clean":
        assert view["available"] and asset["disaster_stop"] and asset["venue_units"] == "2"
        assert guards.entry_hold(get_db_best_effort, netting_account="wrong") == "netting_scope_unknown"
    else:
        assert issue in view["reasons"] and view["budget"]["remaining_usd"] is None
        assert view["legs"] and not ex.cancelled


@pytest.mark.parametrize("cross_zero", [True, False])
def test_manual_reduction_releases_only_the_confirmed_part_of_a_shared_leg(
    ex: FakeExchange,
    monkeypatch: pytest.MonkeyPatch,
    cross_zero: bool,
) -> None:
    from forven.api_domains import paper_control as pc
    from forven.exchange import hyperliquid as hl

    monkeypatch.setattr(pc, "_live_testnet", lambda: False)
    monkeypatch.setattr(pc, "_live_vault_for_trade", lambda trade: None)
    monkeypatch.setattr(hl, "resolve_configured_testnet", lambda **kwargs: False)
    market_order = ex.market_order

    def maintenance(*args: object, **kwargs: object) -> dict:
        # Fakes stand in for SDK signing. The netting owner must claim this trade.
        assert kwargs.pop("maintenance").purpose == "close"
        assert kwargs.pop("close_lot") == ("T1", 2.0)
        return market_order(*args, **kwargs)

    def reduce(*args: object, **kwargs: object) -> dict:
        assert kwargs.pop("close_lot") == ("T1", 2.0)
        return ex.close_position(*args, **kwargs)

    monkeypatch.setattr(hl, "market_order", maintenance)
    monkeypatch.setattr(hl, "close_position", reduce)
    _row("T1", "S1", "long", 2, 190)
    if cross_zero:
        _row("T2", "S2", "short", 1.5, 210)
    with get_db() as conn:
        conn.execute("UPDATE trades SET fill_entry_price=200")
        row = dict(conn.execute("SELECT * FROM trades WHERE id='T1'").fetchone())
    ex.positions["SOL"] = netting.book_net("SOL")
    assert pc._live_reduce(row, 1.0) == (200, 1)
    assert ex.positions["SOL"] == (-0.5 if cross_zero else 1.0)
    assert netting.expected_position("SOL") == ex.positions["SOL"]
    assert "T1" in netting._filled_closes
    assert "error" in netting.close_position("SOL", 1, "sell", testnet=False, trade_id="T1")
    pc._record_manual_reduction(row, 1, 1, 200)
    assert netting.expected_position("SOL") == ex.positions["SOL"]
    assert "T1" not in netting._filled_closes
    assert len(ex.orders) == 1 and ex.orders[0]["reduce_only"] is not cross_zero
    with get_db() as conn:
        assert conn.execute("SELECT size FROM trades WHERE id='T1'").fetchone()[0] == 1
        assert not conn.execute("SELECT 1 FROM live_netting_closing WHERE trade_id='T1'").fetchone()


@pytest.mark.parametrize("method,failed", [("get_positions","positions"), ("get_open_orders","orders")])
def test_failed_netting_read_retires_old_proof_without_touching_stops(
    ex: FakeExchange, monkeypatch: pytest.MonkeyPatch, method: str, failed: str,
) -> None:
    import ssl
    import time

    from forven.db import get_db_best_effort, kv_get
    from forven.exchange import hyperliquid as hl
    from forven.portfolio import book, guards
    from tests.test_portfolio_observation import state

    now = time.time()
    account = netting._stop_account(True)
    info = state(now)
    info.update(last_mark_check_at=now, last_prices={"SOL":200})
    kv_set("daemon_state", info)
    _row("M", "S1", "long", 2, 190, extra={"netting_account": account, "effective_stop_price": 195})
    with get_db() as conn:
        conn.execute("UPDATE trades SET fill_entry_price=200")
    ex.positions["SOL"] = 2
    netting.sweep()
    netting.sweep()
    assert guards.entry_hold(get_db_best_effort) is None
    old = kv_get(netting.SWEEP_KV_KEY)
    stops = netting._tracked_stops()
    with monkeypatch.context() as broken:
        def fail(**kwargs: object) -> None:
            raise ssl.SSLEOFError("fixture transport unavailable")
        broken.setattr(hl, method, fail)
        with pytest.raises(ssl.SSLEOFError):
            netting.sweep()
    assert netting._tracked_stops() == stops and not ex.orders and not ex.cancelled
    assert _status("M") == "OPEN"
    current = kv_get(netting.SWEEP_KV_KEY)
    assert current["last_success_at"] == old["at"]
    assert current["read_failed"] == failed and "positions" not in current
    assert "fixture" not in json.dumps(current)
    assert not netting._publish_sweep(old["started_ns"],old)
    assert guards.entry_hold(get_db_best_effort) == "netting_read_failed"
    with get_db() as conn:
        view = book.read(conn)
    assert not view["available"] and view["entry_permission"] == "held"
    assert view["exit_health"] == "review" and view["assets"][0]["venue_units"] is None
    assert "netting_read_failed" in view["reasons"]
    netting.sweep()
    assert not netting._publish_sweep(current["started_ns"],current)
    assert guards.entry_hold(get_db_best_effort) is None


@pytest.mark.parametrize(
    ("request_px", "places", "accepted"),
    [
        (0.124565, 0, "0.12456"),  # half to even, not a tolerance band
        (0.124575, 0, "0.12458"),
        (0.0412747, 0, "0.041275"),
        (0.0412747, 2, "0.0413"),  # venue decimal limit wins
        (6.4207535, 2, "6.4208"),
        (184.017, 2, "184.02"),
        (123456.1, 5, "123456"),
    ],
)
def test_stop_tick_uses_the_placement_rule_and_exact_reported_value(
    monkeypatch: pytest.MonkeyPatch, request_px: float, places: int, accepted: str,
) -> None:
    from decimal import Decimal

    from forven.exchange import hyperliquid as hl
    from forven.portfolio.protection import verified_stop_tick

    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {"TEST": places})
    submitted = hl.round_to_tick(request_px, "TEST", hl.constants.MAINNET_API_URL)
    assert Decimal(str(submitted)) == Decimal(accepted)
    padded = accepted + ("0" if "." in accepted else ".0")
    assert verified_stop_tick(request_px, padded, places) == Decimal(accepted)
    for bad in (Decimal(accepted) - Decimal("0.00000001"), Decimal(accepted) + Decimal("0.00000001")):
        with pytest.raises(ValueError, match="trigger_mismatch"):
            verified_stop_tick(request_px, bad, places)


def _reported_stop() -> dict:
    return {
        "coin": "TEST", "oid": 73, "sz": "2", "side": "B", "reduceOnly": True,
        "isTrigger": True, "triggerPx": "0.12456", "orderType": "Stop Market",
        "children": [],
    }


def test_large_integer_price_keeps_the_placement_and_evidence_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.exchange import hyperliquid as hl
    from forven.portfolio.protection import verified_stop_tick

    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {"TEST": 5})
    assert hl.quantize_price(1e99, "TEST", hl.constants.MAINNET_API_URL) == 1e99
    with pytest.raises(ValueError, match="invalid_number"):
        verified_stop_tick(1e99, "1e99", 5)


def test_mainnet_stop_prices_share_one_metadata_read_and_never_mix_assets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.exchange import hyperliquid as hl

    seen = []

    def precision(url: str) -> dict[str, int]:
        seen.append(url)
        return {"TEST": 0, "SECOND": 2}

    monkeypatch.setattr(hl, "_get_sz_decimals", precision)
    tracked = {
        "TEST": {"price": 0.124565, "oid": "73", "size": 2, "direction": "short"},
        "SECOND": {"price": 0.124565, "oid": "74", "size": 2, "direction": "long"},
    }
    second = dict(_reported_stop(), coin="SECOND", oid=74, side="A", triggerPx="0.1246")
    orders = netting._orders_by_coin([_reported_stop(), second])
    ids, ticks = netting._observed_stops(tracked, orders, testnet=False)
    assert seen == [hl.constants.MAINNET_API_URL]
    assert ids == {"TEST": "73", "SECOND": "74"}
    assert ticks["TEST"]["price"] == "0.12456" and ticks["SECOND"]["price"] == "0.1246"
    second["triggerPx"] = "0.12456"
    ids, ticks = netting._observed_stops(tracked, orders, testnet=False)
    assert ids == {"TEST": "73"} and set(ticks) == {"TEST"}


def test_duplicate_trigger_evidence_never_uses_last_order_wins() -> None:
    first = _reported_stop()
    with pytest.raises(ValueError, match="Incomplete exchange orders"):
        netting._orders_by_coin([first, dict(first, oid="73", triggerPx="0.12457")])


@pytest.mark.parametrize(
    "changes",
    [
        {"triggerPx": "0.12457"}, {"triggerPx": "0.12455"}, {"triggerPx": "0.124565"},
        {"triggerPx": "nan"}, {"triggerPx": "0"}, {"reduceOnly": False}, {"reduce_only": False},
        {"isTrigger": False}, {"orderType": "Take Profit Market"}, {"orderType": "Stop Limit"},
        {"tpsl": "tp"}, {"children": [{"reduceOnly": False}]}, {"side": "A"}, {"sz": "2.1"},
        {"coin": "OTHER"}, {"oid": 74},
        *({k: None} for k in ("triggerPx", "sz", "isTrigger", "reduceOnly", "orderType", "side")),
    ],
)
def test_stop_tick_rejects_incomplete_or_different_mainnet_order(
    monkeypatch: pytest.MonkeyPatch, changes: dict,
) -> None:
    from forven.exchange import hyperliquid as hl

    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {"TEST": 0})
    tracked = {"TEST": {"price": 0.124565, "oid": "73", "size": 2, "direction": "short"}}
    actual = {k: v for k, v in {**_reported_stop(), **changes}.items() if v is not None}
    assert netting._observed_stops(tracked, netting._orders_by_coin([actual]), testnet=False) == ({}, {})


@pytest.mark.parametrize("decimals", [None, -1, 7, True, "0", 1.5])
def test_stop_tick_never_uses_unknown_precision(
    monkeypatch: pytest.MonkeyPatch, decimals: object,
) -> None:
    from forven.exchange import hyperliquid as hl

    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {"TEST": decimals})
    tracked = {"TEST": {"price": 0.124565, "oid": "73", "size": 2, "direction": "short"}}
    orders = netting._orders_by_coin([_reported_stop()])
    assert netting._observed_stops(tracked, orders, testnet=False) == ({}, {})


def test_observed_stops_and_book_net_tolerate_ieee754_multi_leg_sum_noise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.exchange import hyperliquid as hl

    # Two ETH legs whose IEEE-754 float sum is 0.037500000000000006 instead of 0.0375.
    rows = [
        {"coin": "ETH", "side": 1, "size": 0.0142},
        {"coin": "ETH", "side": 1, "size": 0.0233},
    ]
    assert netting.book_net("ETH", rows) == 0.0375

    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {"ETH": 4})
    tracked = {
        "ETH": {
            "price": 1464.586139442209,
            "oid": "643704577518",
            "size": 0.0142 + 0.0233,  # 0.037500000000000006
            "direction": "long",
        }
    }
    order = {
        **_reported_stop(),
        "coin": "ETH",
        "oid": 643704577518,
        "side": "A",
        "sz": "0.0375",
        "triggerPx": "1464.6",
    }
    ids, ticks = netting._observed_stops(tracked, netting._orders_by_coin([order]), testnet=False)
    assert ids == {"ETH": "643704577518"}
    assert ticks["ETH"]["price"] == "1464.6"

    # A real lot mismatch (1e-4 ETH, far above 1e-12 conversion noise) is still rejected.
    short_order = {**order, "sz": "0.0374"}
    assert netting._observed_stops(tracked, netting._orders_by_coin([short_order]), testnet=False) == ({}, {})


def test_sweep_verifies_rounded_stop_without_replacing_or_rewriting_it(
    ex: FakeExchange, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from forven.db import get_db_best_effort, kv_get
    from forven.exchange import hyperliquid as hl
    from forven.portfolio import book, guards
    from tests.test_portfolio_observation import state

    monkeypatch.setattr(hl, "resolve_configured_testnet", lambda default_testnet=True: False)
    account = netting._stop_account(False)
    assert account
    now = int(time.time())
    snapshot = state(now)
    snapshot["exchange_account"]["network"] = "mainnet"
    snapshot.update(last_mark_check_at=now, last_prices={"SOL": 200})
    kv_set("daemon_state", snapshot)
    _row("T", "S1", "long", 2, 191.234, extra={"netting_account": account})
    with get_db() as conn:
        conn.execute("UPDATE trades SET fill_entry_price=200 WHERE id='T'")
    ex.positions["SOL"] = 2
    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {"SOL": 2})
    netting.sweep()
    assert guards.entry_hold(get_db_best_effort) == "protection_unknown"
    stop = kv_get(netting._stop_receipt_key("SOL"))
    assert stop["account"] == account
    actual = hl.round_to_tick(stop["price"], "SOL", hl.constants.MAINNET_API_URL)
    assert actual != stop["price"]
    order = {**_reported_stop(), "coin": "SOL", "side": "A", "triggerPx": str(actual), "oid": int(stop["oid"])}
    sequence = ex.next_oid
    netting.sweep(open_orders=[order])
    fresh = kv_get(netting.SWEEP_KV_KEY)
    assert fresh["resting_stops"] == {"SOL": stop["oid"]}
    assert fresh["resting_stop_ticks"]["SOL"]["price"] == str(actual)
    assert guards.entry_hold(get_db_best_effort, netting_account=account) is None
    assert guards.entry_hold(get_db_best_effort, netting_account="other") == "netting_scope_unknown"
    with get_db() as conn:
        assert book.read(conn)["assets"][0]["disaster_stop"] == str(actual)
    for corrupt in (None, {}, {"price": str(actual + 0.01)}, {"oid": "different"}, {"size_decimals": None}):
        damaged = json.loads(json.dumps(fresh))
        if corrupt is None:
            del damaged["resting_stop_ticks"]
        elif not corrupt:
            damaged["resting_stop_ticks"] = {}
        else:
            damaged["resting_stop_ticks"]["SOL"].update(corrupt)
        kv_set(netting.SWEEP_KV_KEY, damaged)
        assert guards.entry_hold(get_db_best_effort) == "protection_unknown"
    netting.sweep(open_orders=[dict(order, triggerPx=str(actual - 0.01))])
    assert guards.entry_hold(get_db_best_effort) == "protection_unknown"
    with monkeypatch.context() as context:
        def unavailable(url: str) -> dict:
            raise TimeoutError("no metadata")

        context.setattr(hl, "_get_sz_decimals", unavailable)
        netting.sweep(open_orders=[order])
        assert guards.entry_hold(get_db_best_effort) == "protection_unknown"
    netting.sweep(open_orders=[order])
    assert guards.entry_hold(get_db_best_effort) is None
    assert ex.next_oid == sequence and not ex.cancelled and not ex.orders
    assert stop == kv_get(netting._stop_receipt_key("SOL"))


def test_carried_residual_never_cancels_last_protection(ex: FakeExchange) -> None:
    _row("T1", "S1", "long", 1.0, 190.0)
    assert netting.refresh_disaster_stop("SOL") == "placed"
    _close_row("T1")
    netting._set_carry("SOL", 0.04)
    assert netting.disaster_level([], 0.04, 0.5) is None
    assert netting.refresh_disaster_stop("SOL") == "failed"
    assert len(ex.stops) == 1 and not ex.cancelled
    assert ex.alerts[-1]["event"] == "live_netting_disaster_stop_failed"
