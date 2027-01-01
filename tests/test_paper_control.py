"""Tests for the manual paper-position controls (forven/api_domains/paper_control.py).

Covers the domain write paths (close / partial / open / adjust SL-TP / flip / pause)
against an isolated DB, plus the scanner's absolute-SL/TP helper and the
clean-close-reason contract that keeps manual closes out of the synthetic-reason
rollup warning.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import forven.api_domains.paper_control as pc
import forven.scanner as scanner_mod

# Mirror frontend PaperSessionSummary.svelte SYNTHETIC_REASON_TOKENS — manual close
# reasons must contain none of these or the rollup flags them as fabricated.
SYNTHETIC_REASON_TOKENS = ("reconcile", "stale", "sweep", "unspecified", "force")

STRATEGY_ID = "S99001"


def _iso(minutes_ago: float = 0.0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _insert_paper_strategy(strategy_id: str = STRATEGY_ID, *, symbol: str = "BTC/USDT") -> None:
    from forven.db import get_db

    with get_db() as conn:
        conn.execute(
            """INSERT INTO strategies (id, name, type, symbol, timeframe, params, stage, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, 'paper', 'paper', ?, ?)""",
            (
                strategy_id,
                strategy_id,
                "rule_engine",
                symbol,
                "15m",
                json.dumps({"leverage": 1.0}),
                _iso(600),
                _iso(600),
            ),
        )


def _insert_open_trade(
    trade_id: str,
    *,
    strategy_id: str = STRATEGY_ID,
    asset: str = "BTC",
    direction: str = "long",
    size: float = 2.0,
    entry_price: float = 100.0,
    leverage: float = 1.0,
    source: str | None = None,
    signal_data: dict | None = None,
) -> None:
    from forven.db import get_db

    sd = dict(signal_data or {})
    if source is not None:
        sd.setdefault("source", source)
    with get_db() as conn:
        conn.execute(
            """INSERT INTO trades (id, strategy, strategy_id, asset, direction, entry_price,
                   signal_entry_price, fill_entry_price, size, risk_pct, leverage, status,
                   execution_type, source, signal_data, opened_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', 'paper', ?, ?, ?)""",
            (
                trade_id,
                strategy_id,
                strategy_id,
                asset,
                direction,
                entry_price,
                entry_price,
                entry_price,
                size,
                0.01,
                leverage,
                source,
                json.dumps(sd),
                _iso(30),
            ),
        )


def _set_mid(asset: str, price: float) -> None:
    from forven.db import kv_set

    kv_set("daemon_state", {"last_tick_ts": datetime.now(timezone.utc).timestamp(), "last_prices": {asset: price}})


@pytest.fixture(autouse=True)
def _force_cached_mid_in_manual_fills(monkeypatch):
    """Manual fills now read the venue DIRECTLY (_fresh_manual_mark) so a hand open/close lands at
    the live price, not the cached daemon mid. These cases pin the price via _set_mid
    (daemon_state['last_prices']), so disable the live read and let the helper fall back to that
    mid. The direct-read path itself is covered by tests/test_manual_fill_freshness.py."""
    import forven.market_data as md

    def _venue_unavailable(*args, **kwargs):
        raise RuntimeError("live venue read disabled in tests")

    monkeypatch.setattr(md, "fetch_binance_prices", _venue_unavailable)
    monkeypatch.setattr(md, "resolve_market_data_source", lambda: "binance")
    # Live manual opens must configure venue leverage before entry. Individual
    # tests override this when exercising the fail-closed branch.
    import forven.exchange.hyperliquid as hl

    monkeypatch.setattr(hl, "set_leverage", lambda *a, **k: {"status": "ok"})


def _get_trade(trade_id: str) -> dict | None:
    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
    return dict(row) if row else None


# ── Pure: scanner absolute SL/TP helper ─────────────────────────────────────
def test_manual_price_exit_reason_long():
    sd = {"stop_loss_price": 90.0, "take_profit_price": 110.0}
    assert scanner_mod._manual_price_exit_reason(89.0, "long", sd) == "stop_loss"
    assert scanner_mod._manual_price_exit_reason(111.0, "long", sd) == "take_profit"
    assert scanner_mod._manual_price_exit_reason(100.0, "long", sd) is None


def test_manual_price_exit_reason_short():
    sd = {"stop_loss_price": 110.0, "take_profit_price": 90.0}
    assert scanner_mod._manual_price_exit_reason(111.0, "short", sd) == "stop_loss"
    assert scanner_mod._manual_price_exit_reason(89.0, "short", sd) == "take_profit"
    assert scanner_mod._manual_price_exit_reason(100.0, "short", sd) is None


def test_manual_price_exit_reason_ignores_missing_levels():
    assert scanner_mod._manual_price_exit_reason(50.0, "long", {}) is None
    assert scanner_mod._manual_price_exit_reason(None, "long", {"stop_loss_price": 10.0}) is None


# ── DB-backed control paths ─────────────────────────────────────────────────
def test_close_paper_position(forven_db):
    _insert_paper_strategy()
    _insert_open_trade("E100", entry_price=100.0, size=2.0)
    _set_mid("BTC", 110.0)

    session = pc.close_paper_position(STRATEGY_ID, reason="done")

    trade = _get_trade("E100")
    assert trade["status"] == "CLOSED"
    sd = json.loads(trade["signal_data"])
    assert sd["close_reason"] == "manual_close"
    assert sd["source"] == "manual"
    # long 100 -> 110, size 2 => +20
    assert trade["pnl_usd"] == pytest.approx(20.0, abs=1e-6)
    assert session.get("position") is None


def test_manual_close_reason_is_not_synthetic(forven_db):
    _insert_paper_strategy()
    _insert_open_trade("E101")
    _set_mid("BTC", 100.0)

    pc.close_paper_position(STRATEGY_ID)
    reason = json.loads(_get_trade("E101")["signal_data"])["close_reason"]
    assert not any(token in reason.lower() for token in SYNTHETIC_REASON_TOKENS)


def test_partial_close_keeps_residual(forven_db):
    _insert_paper_strategy()
    _insert_open_trade("E102", entry_price=100.0, size=4.0)
    _set_mid("BTC", 110.0)

    pc.partial_close_paper_position(STRATEGY_ID, pct=50.0)

    parent = _get_trade("E102")
    assert parent["status"] == "OPEN"
    assert parent["size"] == pytest.approx(2.0, abs=1e-6)
    parent_sd = json.loads(parent["signal_data"])
    assert len(parent_sd["partial_closes"]) == 1
    child_id = parent_sd["partial_closes"][0]["child_id"]
    child = _get_trade(child_id)
    assert child["status"] == "CLOSED"
    assert child["size"] == pytest.approx(2.0, abs=1e-6)
    child_sd = json.loads(child["signal_data"])
    assert child_sd["close_reason"] == "manual_partial_close"
    # closed leg: 2 units, 100 -> 110 => +20
    assert child["pnl_usd"] == pytest.approx(20.0, abs=1e-6)


def test_open_manual_position(forven_db):
    _insert_paper_strategy()
    _set_mid("BTC", 100.0)

    pc.open_manual_position(
        STRATEGY_ID, direction="short", size=1.5, leverage=2.0, stop_loss_price=110.0, take_profit_price=90.0
    )

    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM trades WHERE strategy_id = ? AND status = 'OPEN'", (STRATEGY_ID,)
        ).fetchone()
    trade = dict(row)
    assert trade["direction"] == "short"
    assert trade["size"] == pytest.approx(1.5, abs=1e-6)
    assert trade["execution_type"] == "paper"
    sd = json.loads(trade["signal_data"])
    assert sd["source"] == "manual"
    assert sd["stop_loss_price"] == 110.0
    assert sd["take_profit_price"] == 90.0
    # local-only paper: no exchange order id -> exempt from reconciler/stale-sweep
    assert "entry_exchange_order_id" not in sd


def test_open_manual_rejects_when_already_open(forven_db):
    from fastapi import HTTPException

    _insert_paper_strategy()
    _insert_open_trade("E103")
    _set_mid("BTC", 100.0)

    with pytest.raises(HTTPException):
        pc.open_manual_position(STRATEGY_ID, direction="long", size=1.0)


def test_open_manual_rejects_inverted_stop(forven_db):
    from fastapi import HTTPException

    _insert_paper_strategy()
    _set_mid("BTC", 100.0)

    # long stop above the mid would fire instantly -> rejected
    with pytest.raises(HTTPException):
        pc.open_manual_position(STRATEGY_ID, direction="long", size=1.0, stop_loss_price=120.0)


def test_adjust_stop_loss_and_take_profit(forven_db):
    _insert_paper_strategy()
    _insert_open_trade("E104", direction="long", entry_price=100.0)
    _set_mid("BTC", 100.0)

    pc.adjust_stop_loss(STRATEGY_ID, price=95.0)
    pc.adjust_take_profit(STRATEGY_ID, price=120.0)
    sd = json.loads(_get_trade("E104")["signal_data"])
    assert sd["stop_loss_price"] == 95.0
    assert sd["stop_loss_source"] == "manual"
    assert sd["take_profit_price"] == 120.0
    assert sd["take_profit_source"] == "manual"

    # clearing removes the level
    pc.adjust_stop_loss(STRATEGY_ID, price=None)
    sd2 = json.loads(_get_trade("E104")["signal_data"])
    assert "stop_loss_price" not in sd2


def test_set_manual_pause(forven_db):
    _insert_paper_strategy()
    _insert_open_trade("E105")
    _set_mid("BTC", 100.0)

    pc.set_manual_pause(STRATEGY_ID, paused=True)
    assert json.loads(_get_trade("E105")["signal_data"])["manual_pause"] is True
    pc.set_manual_pause(STRATEGY_ID, paused=False)
    assert json.loads(_get_trade("E105")["signal_data"])["manual_pause"] is False


def test_flip_position(forven_db):
    _insert_paper_strategy()
    _insert_open_trade("E106", direction="long", entry_price=100.0, size=2.0)
    _set_mid("BTC", 105.0)

    pc.flip_position(STRATEGY_ID)

    old = _get_trade("E106")
    assert old["status"] == "CLOSED"
    assert json.loads(old["signal_data"])["close_reason"] == "manual_flip_close"

    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM trades WHERE strategy_id = ? AND status = 'OPEN'", (STRATEGY_ID,)
        ).fetchone()
    new_trade = dict(row)
    assert new_trade["direction"] == "short"
    assert new_trade["size"] == pytest.approx(2.0, abs=1e-6)
    new_sd = json.loads(new_trade["signal_data"])
    assert new_sd["source"] == "manual"
    assert new_sd["flipped_from"] == "E106"


def _insert_live_trade(
    trade_id: str,
    *,
    strategy_id: str = STRATEGY_ID,
    asset: str = "BTC",
    direction: str = "long",
    size: float = 1.0,
    entry_price: float = 100.0,
    book: str | None = None,
) -> None:
    """A live, exchange-backed open trade (execution_type='live' + entry order id)."""
    from forven.db import get_db

    sd = {"source": "scanner", "entry_exchange_order_id": "OID-ENTRY"}
    with get_db() as conn:
        conn.execute(
            """INSERT INTO trades (id, strategy, strategy_id, asset, direction, entry_price,
                   signal_entry_price, fill_entry_price, size, risk_pct, leverage, status,
                   execution_type, source, book, signal_data, opened_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', 'live', 'scanner', ?, ?, ?)""",
            (
                trade_id, strategy_id, strategy_id, asset, direction, entry_price,
                entry_price, entry_price, size, 0.01, 1.0, book, json.dumps(sd), _iso(30),
            ),
        )


def _enable_books(*, long_addr: str | None = None, short_addr: str | None = None) -> None:
    from forven.db import kv_set

    settings = {"live_books_enabled": True}
    if long_addr is not None:
        settings["hyperliquid_long_book_address"] = long_addr
    if short_addr is not None:
        settings["hyperliquid_short_book_address"] = short_addr
    kv_set("forven:settings", settings)


def test_trade_is_live_classification(forven_db):
    paper = {"execution_type": "paper", "signal_data": "{}"}
    live = {"execution_type": "live", "signal_data": json.dumps({"entry_exchange_order_id": "X"})}
    assert pc._trade_is_live(paper) is False
    assert pc._trade_is_live(live) is True


def test_live_close_places_order_and_clean_reason(forven_db, monkeypatch):
    import forven.exchange.hyperliquid as hl

    _insert_paper_strategy()
    _insert_live_trade("L100", direction="long", size=1.0, entry_price=100.0)
    _set_mid("BTC", 110.0)

    calls = {}

    def _fake_close(asset, size, side="sell", testnet=True, **kw):
        calls["close"] = (asset, size, side)
        return {"exit_price": 110.0, "filled_size": size, "order_id": "OID-EXIT"}

    monkeypatch.setattr(hl, "close_position", _fake_close)
    monkeypatch.setattr(pc, "_live_testnet", lambda: True)

    pc.close_paper_position(STRATEGY_ID, reason="flatten")

    assert calls["close"] == ("BTC", 1.0, "sell")  # long -> reduce-only sell
    trade = _get_trade("L100")
    assert trade["status"] == "CLOSED"
    sd = json.loads(trade["signal_data"])
    assert sd["close_reason"] == "manual_close"
    assert not any(t in sd["close_reason"].lower() for t in SYNTHETIC_REASON_TOKENS)
    assert sd["exit_exchange_order_id"] == "OID-EXIT"


def test_live_close_partial_fill_keeps_residual_open(forven_db, monkeypatch):
    import forven.exchange.hyperliquid as hl

    _insert_paper_strategy()
    _insert_live_trade("L-PARTIAL", direction="long", size=1.0, entry_price=100.0)
    _set_mid("BTC", 105.0)
    monkeypatch.setattr(
        hl,
        "close_position",
        lambda *a, **k: {"exit_price": 105.0, "filled_size": 0.4, "order_id": "OID-PART"},
    )

    pc.close_paper_position(STRATEGY_ID)

    trade = _get_trade("L-PARTIAL")
    assert trade["status"] == "OPEN"
    assert trade["size"] == pytest.approx(0.6)
    sd = json.loads(trade["signal_data"])
    assert sd["pending_close_reconcile"] is True
    assert sd["close_execution_outcome"] == "partial"
    assert sd["close_residual_size"] == pytest.approx(0.6)


def test_live_partial_close_books_only_confirmed_size(forven_db, monkeypatch):
    import forven.exchange.hyperliquid as hl
    from forven.db import get_db

    _insert_paper_strategy()
    _insert_live_trade("L-REDUCE", direction="long", size=2.0, entry_price=100.0)
    _set_mid("BTC", 105.0)
    monkeypatch.setattr(
        hl,
        "close_position",
        lambda *a, **k: {"exit_price": 105.0, "filled_size": 0.4, "order_id": "OID-REDUCE"},
    )

    pc.partial_close_paper_position(STRATEGY_ID, pct=50.0)

    assert _get_trade("L-REDUCE")["size"] == pytest.approx(1.6)
    with get_db() as conn:
        child = conn.execute("SELECT * FROM trades WHERE signal_data LIKE '%partial_of%'").fetchone()
    assert dict(child)["size"] == pytest.approx(0.4)


def test_live_open_respects_gate(forven_db, monkeypatch):
    from fastapi import HTTPException

    _insert_paper_strategy()
    _set_mid("BTC", 100.0)
    monkeypatch.setattr(pc, "_session_is_live", lambda session: True)
    monkeypatch.setattr(pc.risk_mod, "can_open", lambda *a, **k: (False, 0.0, "kill switch active"))

    with pytest.raises(HTTPException) as exc:
        pc.open_manual_position(STRATEGY_ID, direction="long", size=1.0)
    assert exc.value.status_code == 409


def test_live_open_requires_protective_stop(forven_db, monkeypatch):
    # RISK-3: a manual LIVE open with no stop is a naked, unbounded-loss real
    # position — refuse it (the gate passes, so this is the stop guard firing).
    from fastapi import HTTPException

    _insert_paper_strategy()
    _set_mid("BTC", 100.0)
    monkeypatch.setattr(pc, "_session_is_live", lambda session: True)
    monkeypatch.setattr(pc.risk_mod, "can_open", lambda *a, **k: (True, 0.01, "ok"))

    with pytest.raises(HTTPException) as exc:
        pc.open_manual_position(STRATEGY_ID, direction="long", size=1.0)  # no stop_loss_price
    assert exc.value.status_code == 400
    assert "protective stop" in exc.value.detail.lower()


def test_live_flip_reverses_with_a_stop_not_stranded_flat(forven_db, monkeypatch):
    # #1 regression: the live flip used to call _live_open(stop_loss_price=None), which 400s
    # on the RISK-3 stop guard AFTER the close already executed — leaving the account FLAT
    # instead of reversed. The flip must derive a re-anchored protective stop for the reversed
    # side (from the execution profile, floored) and pass it, so the position actually flips.
    _insert_paper_strategy()
    _insert_live_trade("L200", direction="long", size=1.0, entry_price=100.0)
    _set_mid("BTC", 100.0)
    monkeypatch.setattr(pc.risk_mod, "can_open", lambda *a, **k: (True, 0.01, "ok"))
    monkeypatch.setattr(pc.books_mod, "resolve_open_book", lambda direction: (None, None))

    captured: dict = {}
    monkeypatch.setattr(pc, "_live_close_trade", lambda trade, **k: captured.update(closed=True))

    def _capture_open(session_id, strategy_id, asset, direction, **kw):
        captured["open"] = {"direction": direction, **kw}

    monkeypatch.setattr(pc, "_live_open", _capture_open)

    pc.flip_position(STRATEGY_ID)

    assert captured.get("closed") is True                 # closed first
    assert captured["open"]["direction"] == "short"        # reversed
    sl = captured["open"]["stop_loss_price"]
    assert sl is not None and sl > 0                       # NOT None — would have 400'd/stranded
    assert sl > 100.0                                      # a short's stop is ABOVE the mark


def test_live_stop_replace_keeps_old_stop_when_new_placement_fails(forven_db, monkeypatch):
    # #3: place-before-cancel. If the NEW stop placement is rejected, the OLD resting stop must
    # NOT be cancelled (the position stays protected) and the DB must not record the un-placed stop.
    from fastapi import HTTPException

    _insert_paper_strategy()
    _insert_live_trade("L300", direction="long", entry_price=100.0, size=1.0)
    pc._update_open_trade_signal_data("L300", {"exchange_stop_order_id": "OLD-STOP", "stop_loss_price": 95.0})

    cancelled: list = []
    monkeypatch.setattr(pc, "_cancel_live_order", lambda asset, oid, vault=None: cancelled.append(oid))

    def _fail_place(kind, trade, price, vault=None):
        raise HTTPException(status_code=502, detail="rejected")

    monkeypatch.setattr(pc, "_place_live_protective", _fail_place)

    pc._apply_levels_to_open_trade(_get_trade("L300"), {"stop_loss": 96.0, "take_profit": None, "trailing_stop_pct": None})

    assert cancelled == []                                     # old stop NOT cancelled -> still protected
    sd = json.loads(_get_trade("L300")["signal_data"])
    assert sd.get("stop_loss_replace_failed") is True
    assert sd.get("exchange_stop_order_id") == "OLD-STOP"      # unchanged
    assert sd.get("stop_loss_price") == pytest.approx(95.0)    # NOT updated to the un-placed 96.0


def test_manual_live_open_flags_rejected_stop_leg_not_recorded_protected(forven_db, monkeypatch):
    # #4: entry FILLED but the bracket stop leg was REJECTED (protective_leg_failed). The manual
    # open must re-arm the stop; if re-arm also fails, flag the trade unarmed + pending reconcile
    # (mirroring the scanner) — never record it as a cleanly-protected position.
    import forven.exchange.hyperliquid as hl
    from forven.db import get_db

    _insert_paper_strategy()
    _set_mid("BTC", 100.0)
    monkeypatch.setattr(pc, "_session_is_live", lambda s: True)
    monkeypatch.setattr(pc, "_live_testnet", lambda: True)
    monkeypatch.setattr(pc.risk_mod, "can_open", lambda *a, **k: (True, 0.01, "ok"))
    monkeypatch.setattr(pc.risk_mod, "register", lambda *a, **k: None)
    monkeypatch.setattr(hl, "market_order", lambda *a, **k: {
        "entry_price": 100.0, "filled_size": 1.0, "order_id": "E-OID",
        "protective_leg_failed": ["stop"], "stop_order_id": None,
    })
    monkeypatch.setattr(hl, "place_protective_stop", lambda *a, **k: {"error": "rejected again"})

    pc.open_manual_position(STRATEGY_ID, direction="long", size=1.0, stop_loss_price=95.0)

    with get_db() as conn:
        row = conn.execute(
            "SELECT signal_data FROM trades WHERE strategy_id = ? AND status = 'OPEN'", (STRATEGY_ID,)
        ).fetchone()
    sd = json.loads(dict(row)["signal_data"])
    assert sd.get("protective_stop_unarmed") is True
    assert sd.get("pending_open_reconcile") is True


def test_live_open_places_market_order_and_registers(forven_db, monkeypatch):
    import forven.exchange.hyperliquid as hl

    _insert_paper_strategy()
    _set_mid("BTC", 100.0)
    monkeypatch.setattr(pc, "_session_is_live", lambda session: True)
    monkeypatch.setattr(pc, "_live_testnet", lambda: True)
    monkeypatch.setattr(pc.risk_mod, "can_open", lambda *a, **k: (True, 0.01, "ok"))

    registered = {}
    monkeypatch.setattr(pc.risk_mod, "register", lambda *a, **k: registered.update({"called": True}))

    placed = {}

    def _fake_market(asset, side, size, stop_loss_price=None, take_profit_price=None, testnet=True, **kw):
        placed.update(kw)
        return {
            "entry_price": 100.5,
            "filled_size": size,
            "entry_order_id": "OID-ENTRY-NEW",
            "stop_order_id": "OID-STOP" if stop_loss_price else None,
        }

    monkeypatch.setattr(hl, "market_order", _fake_market)

    pc.open_manual_position(
        STRATEGY_ID,
        direction="long",
        size=2.0,
        stop_loss_price=90.0,
        idempotency_key="intent-123",
    )

    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM trades WHERE strategy_id = ? AND status = 'OPEN'", (STRATEGY_ID,)
        ).fetchone()
    trade = dict(row)
    assert trade["execution_type"] == "live"
    sd = json.loads(trade["signal_data"])
    assert sd["source"] == "manual"
    assert sd["entry_exchange_order_id"] == "OID-ENTRY-NEW"
    assert sd["exchange_stop_order_id"] == "OID-STOP"
    assert sd["stop_loss_price"] == 90.0
    assert sd["manual_open_idempotency_key"] == "intent-123"
    assert placed["idempotency_key"] == "manual-open:intent-123"
    assert registered.get("called") is True


def test_live_open_sets_leverage_before_market_order(forven_db, monkeypatch):
    import forven.exchange.hyperliquid as hl

    _insert_paper_strategy()
    _set_mid("BTC", 100.0)
    monkeypatch.setattr(pc, "_session_is_live", lambda session: True)
    monkeypatch.setattr(pc.risk_mod, "can_open", lambda *a, **k: (True, 0.01, "ok"))
    monkeypatch.setattr(pc.risk_mod, "register", lambda *a, **k: None)
    calls: list[str] = []

    monkeypatch.setattr(
        hl,
        "set_leverage",
        lambda asset, leverage, **kw: calls.append(f"leverage:{asset}:{leverage}") or {"status": "ok"},
    )
    monkeypatch.setattr(
        hl,
        "market_order",
        lambda asset, side, size, **kw: calls.append("market")
        or {"entry_price": 100.0, "filled_size": size, "entry_order_id": "OID-LEV"},
    )

    pc.open_manual_position(
        STRATEGY_ID, direction="long", size=1.0, leverage=3.0, stop_loss_price=95.0
    )

    assert calls == ["leverage:BTC:3.0", "market"]


def test_live_open_unknown_fill_stays_pending_reconcile(forven_db, monkeypatch):
    import forven.exchange.hyperliquid as hl
    from forven.db import get_db

    _insert_paper_strategy()
    _set_mid("BTC", 100.0)
    monkeypatch.setattr(pc, "_session_is_live", lambda session: True)
    monkeypatch.setattr(pc.risk_mod, "can_open", lambda *a, **k: (True, 0.01, "ok"))
    monkeypatch.setattr(pc.risk_mod, "register", lambda *a, **k: None)
    monkeypatch.setattr(
        hl,
        "market_order",
        lambda *a, **k: {
            "entry_price": 103.0,
            "filled_size": 1.0,
            "entry_order_id": "OID-UNKNOWN",
            "fill_price_unknown": True,
        },
    )

    pc.open_manual_position(STRATEGY_ID, direction="long", size=1.0, stop_loss_price=95.0)

    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM trades WHERE strategy_id = ? AND status = 'OPEN'", (STRATEGY_ID,)
        ).fetchone()
    trade = dict(row)
    sd = json.loads(trade["signal_data"])
    assert trade["entry_price"] == pytest.approx(100.0)
    assert sd["pending_open_reconcile"] is True
    assert sd["entry_finalization_state"] == "reconcile_required"
    assert sd["open_fill_unconfirmed_price"] == pytest.approx(103.0)


def test_live_open_leverage_failure_blocks_market_order(forven_db, monkeypatch):
    import forven.exchange.hyperliquid as hl
    from fastapi import HTTPException

    _insert_paper_strategy()
    _set_mid("BTC", 100.0)
    monkeypatch.setattr(pc, "_session_is_live", lambda session: True)
    monkeypatch.setattr(pc.risk_mod, "can_open", lambda *a, **k: (True, 0.01, "ok"))
    monkeypatch.setattr(hl, "set_leverage", lambda *a, **k: {"error": "venue rejected"})
    placed: list[bool] = []
    monkeypatch.setattr(hl, "market_order", lambda *a, **k: placed.append(True))

    with pytest.raises(HTTPException, match="Could not set exchange leverage"):
        pc.open_manual_position(STRATEGY_ID, direction="long", size=1.0, stop_loss_price=95.0)
    assert placed == []


def test_live_open_db_failure_enters_recovery_and_pauses_path(forven_db, monkeypatch):
    import forven.exchange.hyperliquid as hl
    from fastapi import HTTPException

    _insert_paper_strategy()
    _set_mid("BTC", 100.0)
    monkeypatch.setattr(pc, "_session_is_live", lambda session: True)
    monkeypatch.setattr(pc.risk_mod, "can_open", lambda *a, **k: (True, 0.01, "ok"))
    monkeypatch.setattr(
        hl,
        "market_order",
        lambda *a, **k: {
            "entry_price": 100.0,
            "filled_size": 0.4,
            "entry_order_id": "OID-ORPHAN",
            "stop_order_id": "OID-PROTECTED",
        },
    )
    # The reservation now exists before submission. Fail the first post-fill
    # write so the test still exercises recovery of this exact venue response.
    monkeypatch.setattr(
        pc,
        "_update_open_trade_signal_data",
        lambda **kw: (_ for _ in ()).throw(HTTPException(status_code=502, detail="db locked")),
    )
    recovery: dict = {}
    monkeypatch.setattr(pc, "_recover_unpersisted_manual_entry", lambda **kw: recovery.update(kw))

    with pytest.raises(HTTPException, match="db locked"):
        pc.open_manual_position(STRATEGY_ID, direction="long", size=1.0, stop_loss_price=95.0)

    assert recovery["entry_oid"] == "OID-ORPHAN"
    assert recovery["stop_oid"] == "OID-PROTECTED"
    assert recovery["size"] == pytest.approx(0.4)


def test_unpersisted_manual_entry_pauses_and_emits_critical(forven_db, monkeypatch):
    import forven.exchange.hyperliquid as hl
    import forven.notifications as notifications
    import forven.system_pause as system_pause

    paused: list[bool] = []
    emitted: dict = {}
    monkeypatch.setattr(hl, "place_protective_stop", lambda *a, **k: {"error": "no position"})
    monkeypatch.setattr(
        system_pause, "set_system_paused", lambda value, **kw: paused.append(value) or {}
    )
    monkeypatch.setattr(
        notifications, "emit_notification", lambda event_type, **kw: emitted.update(event_type=event_type, **kw)
    )

    pc._recover_unpersisted_manual_entry(
        asset="BTC",
        direction="long",
        size=0.4,
        stop_loss_price=95.0,
        entry_oid="OID-ORPHAN",
        stop_oid=None,
        testnet=True,
        vault=None,
        reason="db locked",
    )

    assert paused == [True]
    assert emitted["event_type"] == "trade_fill_persistence_failed"
    assert emitted["severity"] == "critical"
    assert emitted["dedupe_key"] == "manual-unpersisted:OID-ORPHAN"


def test_live_adjust_stop_places_protective_stop(forven_db, monkeypatch):
    import forven.exchange.hyperliquid as hl

    _insert_paper_strategy()
    _insert_live_trade("L200", direction="long", size=1.0, entry_price=100.0)
    _set_mid("BTC", 100.0)
    monkeypatch.setattr(pc, "_live_testnet", lambda: True)

    placed = {}

    def _fake_stop(asset, direction, size, price, testnet=True, **kw):
        placed["args"] = (asset, direction, size, price)
        return {"stop_order_id": "OID-STOP-2"}

    monkeypatch.setattr(hl, "place_protective_stop", _fake_stop)

    pc.adjust_stop_loss(STRATEGY_ID, price=95.0)

    assert placed["args"] == ("BTC", "long", 1.0, 95.0)
    sd = json.loads(_get_trade("L200")["signal_data"])
    assert sd["stop_loss_price"] == 95.0
    assert sd["exchange_stop_order_id"] == "OID-STOP-2"


def test_manual_stop_replace_places_before_cancel(forven_db, monkeypatch):
    _insert_paper_strategy()
    _insert_live_trade("L-STOP", direction="long", size=1.0, entry_price=100.0)
    _set_mid("BTC", 100.0)
    pc._update_open_trade_signal_data(
        "L-STOP", {"exchange_stop_order_id": "OLD-STOP", "stop_loss_price": 94.0}
    )
    calls: list[str] = []
    monkeypatch.setattr(
        pc,
        "_place_live_protective",
        lambda *a, **k: calls.append("place") or "NEW-STOP",
    )
    monkeypatch.setattr(
        pc,
        "_cancel_live_order",
        lambda *a, **k: calls.append("cancel") or True,
    )

    pc.adjust_stop_loss(STRATEGY_ID, price=95.0)

    assert calls == ["place", "cancel"]
    assert json.loads(_get_trade("L-STOP")["signal_data"])["exchange_stop_order_id"] == "NEW-STOP"


def test_manual_stop_replace_failure_keeps_old_stop(forven_db, monkeypatch):
    from fastapi import HTTPException

    _insert_paper_strategy()
    _insert_live_trade("L-STOP-FAIL", direction="long", size=1.0, entry_price=100.0)
    _set_mid("BTC", 100.0)
    pc._update_open_trade_signal_data(
        "L-STOP-FAIL", {"exchange_stop_order_id": "OLD-STOP", "stop_loss_price": 94.0}
    )
    cancelled: list[str] = []
    monkeypatch.setattr(
        pc,
        "_place_live_protective",
        lambda *a, **k: (_ for _ in ()).throw(HTTPException(status_code=502, detail="rejected")),
    )
    monkeypatch.setattr(pc, "_cancel_live_order", lambda asset, oid, vault=None: cancelled.append(oid) or True)

    with pytest.raises(HTTPException):
        pc.adjust_stop_loss(STRATEGY_ID, price=95.0)

    assert cancelled == []
    sd = json.loads(_get_trade("L-STOP-FAIL")["signal_data"])
    assert sd["exchange_stop_order_id"] == "OLD-STOP"
    assert sd["stop_loss_price"] == pytest.approx(94.0)


# ── Sub-account (direction book) routing ────────────────────────────────────
def test_live_open_routes_to_short_book(forven_db, monkeypatch):
    import forven.exchange.hyperliquid as hl

    _insert_paper_strategy()
    _set_mid("BTC", 100.0)
    _enable_books(short_addr="0xSHORT")
    monkeypatch.setattr(pc, "_session_is_live", lambda session: True)
    monkeypatch.setattr(pc, "_live_testnet", lambda: True)
    monkeypatch.setattr(pc.risk_mod, "can_open", lambda *a, **k: (True, 0.01, "ok"))
    monkeypatch.setattr(pc.risk_mod, "register", lambda *a, **k: None)

    seen = {}

    def _fake_market(asset, side, size, stop_loss_price=None, take_profit_price=None,
                     testnet=True, vault_address=None, **kw):
        seen["vault"] = vault_address
        return {"entry_price": 100.0, "filled_size": size, "entry_order_id": "OID-S"}

    monkeypatch.setattr(hl, "market_order", _fake_market)

    # A live position requires a protective stop (RISK-3); a short's stop sits above entry.
    pc.open_manual_position(STRATEGY_ID, direction="short", size=1.0, stop_loss_price=110.0)

    assert seen["vault"] == "0xSHORT"  # routed to the short sub-account
    from forven.db import get_db

    with get_db() as conn:
        row = conn.execute(
            "SELECT book FROM trades WHERE strategy_id = ? AND status = 'OPEN'", (STRATEGY_ID,)
        ).fetchone()
    assert dict(row)["book"] == "short"


def test_live_open_long_only_skips_short(forven_db, monkeypatch):
    from fastapi import HTTPException

    _insert_paper_strategy()
    _set_mid("BTC", 100.0)
    _enable_books()  # books on, NO short sub-account -> long-only
    monkeypatch.setattr(pc, "_session_is_live", lambda session: True)

    with pytest.raises(HTTPException) as exc:
        pc.open_manual_position(STRATEGY_ID, direction="short", size=1.0)
    assert exc.value.status_code == 409
    assert "LONG ONLY" in str(exc.value.detail)


def test_live_close_routes_to_trade_book(forven_db, monkeypatch):
    import forven.exchange.hyperliquid as hl

    _insert_paper_strategy()
    _enable_books(short_addr="0xSHORT")
    _insert_live_trade("L300", direction="short", size=1.0, entry_price=100.0, book="short")
    _set_mid("BTC", 90.0)
    monkeypatch.setattr(pc, "_live_testnet", lambda: True)

    seen = {}

    def _fake_close(asset, size, side="sell", testnet=True, vault_address=None, **kw):
        seen["vault"] = vault_address
        return {"exit_price": 90.0, "filled_size": size, "order_id": "OID-EXIT"}

    monkeypatch.setattr(hl, "close_position", _fake_close)

    pc.close_paper_position(STRATEGY_ID)

    assert seen["vault"] == "0xSHORT"  # close routed to the short book's sub-account
    assert _get_trade("L300")["status"] == "CLOSED"


# ── Route-level (auth dependency + body validation + status mapping) ─────────
def _client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from forven.routers.paper import router as paper_router

    app = FastAPI()
    app.include_router(paper_router)
    return TestClient(app)


def test_route_close_position(forven_db):
    _insert_paper_strategy()
    _insert_open_trade("E200", entry_price=100.0, size=2.0)
    _set_mid("BTC", 110.0)

    resp = _client().post(f"/api/paper/sessions/{STRATEGY_ID}/close-position", json={"reason": "manual"})
    assert resp.status_code == 200
    assert resp.json().get("position") is None
    assert _get_trade("E200")["status"] == "CLOSED"


def test_route_open_position_validation(forven_db):
    _insert_paper_strategy()
    _set_mid("BTC", 100.0)

    # Missing required `direction` -> 422 from request-body validation.
    resp = _client().post(f"/api/paper/sessions/{STRATEGY_ID}/open-position", json={"size": 1.0})
    assert resp.status_code == 422


def test_route_partial_close(forven_db):
    _insert_paper_strategy()
    _insert_open_trade("E201", entry_price=100.0, size=4.0)
    _set_mid("BTC", 110.0)

    resp = _client().post(f"/api/paper/sessions/{STRATEGY_ID}/partial-close", json={"pct": 25})
    assert resp.status_code == 200
    assert _get_trade("E201")["size"] == pytest.approx(3.0, abs=1e-6)


@pytest.mark.parametrize("case", ["subaccount", "empty", "cached", "paper", "missing", "malformed", "timeout", "no_budget"])
def test_manual_percentage_sizing_requires_current_routed_equity(
    forven_db, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from forven.exchange import hyperliquid as hl

    _insert_paper_strategy()
    _set_mid("BTC", 100.0)
    _enable_books(short_addr="0xSHORT")
    monkeypatch.setattr(pc, "_session_is_live", lambda session: True)
    monkeypatch.setattr(pc, "_live_testnet", lambda: True)
    monkeypatch.setattr(pc.risk_mod, "can_open", lambda *a, **kw: (True, 0 if case == "no_budget" else 0.005, "ok"))
    monkeypatch.setattr(pc.risk_mod, "is_trading_allowed", lambda: (True, "ok"))
    observed = {}
    monkeypatch.setattr(pc.risk_mod, "register", lambda *a, **kw: observed.update(registered=a[4]))

    def account(**kwargs: object) -> dict:
        observed["request"] = kwargs
        if case == "timeout":
            raise TimeoutError("sensitive provider detail")
        result = {"source": "exchange", "accountValue": 500}
        result.update({"cached": {"degraded": True}, "paper": {"source": "paper"},
                       "empty": {"accountValue": 0}, "malformed": {"accountValue": float("nan")},
                       "missing": {"accountValue": None}}.get(case, {}))
        return result

    def calculate(**kwargs: object) -> tuple[float, dict]:
        observed["sizing"] = kwargs
        return 0.25, {}

    def order(asset: str, side: str, size: float, **kwargs: object) -> dict:
        observed["order"] = (size, kwargs.get("vault_address"))
        return {"entry_price": 100.0, "filled_size": size, "entry_order_id": "fixture"}

    monkeypatch.setattr(hl, "get_account_value", account)
    monkeypatch.setattr(hl, "market_order", order)
    monkeypatch.setattr(pc.risk_mod, "calculate_position_size", calculate)
    if case == "subaccount":
        pc.open_manual_position(STRATEGY_ID, direction="short", risk_pct=1.0, stop_loss_price=110.0)
        assert observed["request"] == {"testnet": True, "account_address": "0xSHORT", "require_connection": True}
        assert observed["sizing"]["account_equity"] == 500
        assert observed["sizing"]["risk_pct"] == 0.005
        assert observed["order"] == (0.25, "0xSHORT")
        assert observed["registered"] == 0.005
        from forven.db import get_db
        with get_db() as conn:
            row = conn.execute("SELECT risk_pct FROM trades WHERE strategy_id=?", (STRATEGY_ID,)).fetchone()
            assert row["risk_pct"] == 0.005
    else:
        monkeypatch.setattr(hl, "set_leverage", lambda *a, **kw: pytest.fail("unexpected venue change"))
        with pytest.raises(pc.HTTPException) as caught:
            pc.open_manual_position(STRATEGY_ID, direction="short", risk_pct=1.0, stop_loss_price=110.0)
        assert caught.value.status_code in (409, 502)
        assert "sensitive provider detail" not in caught.value.detail
        assert "sizing" not in observed and "order" not in observed


@pytest.mark.parametrize("force", [False, True])
def test_manual_netted_close_retains_nested_order_and_wallet(forven_db, monkeypatch, force: bool) -> None:
    from types import SimpleNamespace

    from forven import live_netting
    from forven.api_domains import trading

    _insert_paper_strategy()
    _insert_live_trade("L100", direction="long", size=1.0, entry_price=100.0)
    _set_mid("BTC", 110.0)
    monkeypatch.setattr(live_netting, "active_for", lambda vault: True)
    monkeypatch.setattr(live_netting, "_stop_account", lambda testnet: "account")
    monkeypatch.setattr(live_netting, "close_position", lambda *a, **kw: {
        "netting": True, "netting_close_mode": "reduce", "filled_size": 1.0, "exit_price": 110.0,
        "response": {"data": {"statuses": [{"filled": {"oid": 1234}}]}},
    })
    if force:
        assert trading.force_close_trade("L100", SimpleNamespace(reason="test"))["ok"]
    else:
        pc.close_paper_position(STRATEGY_ID, reason="flatten")
    trade = _get_trade("L100")
    assert trade["fill_exit_price"] == 110
    sd = json.loads(trade["signal_data"])
    assert sd["netting_close_account"] == "account"
    assert sd["netting_close_mode"] == "reduce"
    assert sd["exit_exchange_order_id"] == "1234"
