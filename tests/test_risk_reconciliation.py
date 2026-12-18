import json
from pathlib import Path

import pytest

from forven.db import get_db
from forven.exchange import risk as risk_mod


def _insert_open_trade(
    trade_id: str,
    *,
    asset: str,
    direction: str,
    entry_price: float,
    size: float,
    leverage: float = 1.0,
):
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO trades
            (id, strategy, strategy_id, asset, direction, entry_price, size, leverage, status, opened_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', datetime('now'))
            """,
            (
                trade_id,
                f"risk-reconcile-{trade_id}",
                f"risk-reconcile-{trade_id}",
                asset,
                direction,
                entry_price,
                size,
                leverage,
            ),
        )
        conn.execute(
            """
            INSERT INTO portfolio_positions
            (trade_id, asset, direction, strategy, strategy_id, risk_pct, entry_price, correlation_group, opened_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            """,
            (
                trade_id,
                asset,
                direction,
                f"risk-reconcile-{trade_id}",
                f"risk-reconcile-{trade_id}",
                0.01,
                entry_price,
                "crypto_major",
            ),
        )


def _reconcile_with_confirmed_empty_read():
    """RECONCILE-6: the FIRST zero-position read against open live trades is a
    suspicious empty read (guarded — no ghost-close, fetch_unavailable error);
    the SECOND consecutive one confirms a genuine flatten and proceeds. Run
    twice, assert the guard fired, and return the confirmed pass's result."""
    first = risk_mod.reconcile_exchange_positions()
    assert first.get("error_kind") == "fetch_unavailable"
    assert first.get("suspicious_empty_read_streak") == 1
    return risk_mod.reconcile_exchange_positions()


def test_reconcile_exchange_positions_closes_ghost_trade_with_price(forven_db, monkeypatch):
    _insert_open_trade(
        "t-risk-reconcile-1",
        asset="BTC",
        direction="long",
        entry_price=100.0,
        size=1.5,
        leverage=2.0,
    )

    monkeypatch.setattr("forven.exchange.hyperliquid.get_positions", lambda testnet=True: {"positions": []})
    # Confirm verified absence, including orders. Missing local credentials
    # must no longer make an unavailable orders endpoint look empty.
    monkeypatch.setattr("forven.exchange.hyperliquid.get_open_orders", lambda testnet=True: [])
    monkeypatch.setattr(risk_mod, "log_activity", lambda *_args, **_kwargs: None)

    with get_db() as conn:
        conn.execute("UPDATE trades SET opened_at='2020-01-01 00:00:00', fill_exit_price=90 WHERE id='t-risk-reconcile-1'")
    monkeypatch.setattr("forven.exchange.hyperliquid.get_user_fills", lambda *a, **kw: [
        {"coin": "BTC", "dir": "Close Long", "px": "115", "sz": "1", "time": 1600000000002, "fee": "0.2", "oid": 2},
        {"coin": "BTC", "dir": "Close Long", "px": "100", "sz": "0.5", "time": 1600000000001, "fee": "0.1", "oid": 1},
    ])
    monkeypatch.setattr("forven.exchange.hyperliquid.get_all_mids", lambda testnet=True: {"BTC": 130.0})
    result = _reconcile_with_confirmed_empty_read()

    with get_db() as conn:
        trade = conn.execute(
            "SELECT * FROM trades WHERE id=?",
            ("t-risk-reconcile-1",),
        ).fetchone()
        remaining = conn.execute(
            "SELECT COUNT(*) AS count FROM portfolio_positions WHERE trade_id=?",
            ("t-risk-reconcile-1",),
        ).fetchone()

    assert result["synced"] is False
    assert trade["status"] == "CLOSED"
    sd = json.loads(trade["signal_data"])
    assert sd["exit_fee_usd"] == pytest.approx(0.3)
    assert sd["exit_exchange_order_ids"] == ["1", "2"]
    assert sd["close_price_source"] == "exchange_fill_ledger"
    assert trade["exit_price"] == 110.0
    assert trade["fill_exit_price"] == 110.0
    assert trade["net_pnl_pct"] is None  # Only the exit fee was recovered.
    assert trade["signal_exit_price"] == 110.0
    assert trade["pnl_pct"] == 0.2
    # size embeds leverage → pnl_usd = price_move * units; was 30.0 under the old
    # leverage^2 double-count (leverage=2).
    assert trade["pnl_usd"] == 15.0
    assert json.loads(trade["signal_data"])["close_reason"] == "reconcile_missing_on_exchange"
    assert int(remaining["count"]) == 0


def test_reconcile_exchange_positions_marks_incomplete_when_price_missing(forven_db, monkeypatch):
    _insert_open_trade(
        "t-risk-reconcile-2",
        asset="ETH",
        direction="short",
        entry_price=100.0,
        size=2.0,
        leverage=1.0,
    )

    monkeypatch.setattr("forven.exchange.hyperliquid.get_positions", lambda testnet=True: {"positions": []})
    # Confirm verified absence, including orders. Missing local credentials
    # must no longer make an unavailable orders endpoint look empty.
    monkeypatch.setattr("forven.exchange.hyperliquid.get_open_orders", lambda testnet=True: [])
    monkeypatch.setattr("forven.exchange.hyperliquid.get_all_mids", lambda testnet=True: {})
    monkeypatch.setattr(risk_mod, "log_activity", lambda *_args, **_kwargs: None)

    _reconcile_with_confirmed_empty_read()

    with get_db() as conn:
        trade = conn.execute(
            "SELECT status, exit_price, signal_exit_price, pnl_pct, pnl_usd, signal_data FROM trades WHERE id=?",
            ("t-risk-reconcile-2",),
        ).fetchone()

    signal_data = json.loads(trade["signal_data"])
    assert trade["status"] == "CLOSED"
    assert trade["exit_price"] is None
    assert trade["signal_exit_price"] is None
    assert trade["pnl_pct"] is None
    assert trade["pnl_usd"] is None
    assert signal_data["close_incomplete"] is True
    assert signal_data["close_reason"] == "reconcile_missing_on_exchange"


def test_reconcile_exchange_positions_confirms_pending_close_and_cancels_reduce_only_orders(forven_db, monkeypatch):
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO trades
            (id, strategy, strategy_id, asset, direction, entry_price, size, leverage, status, opened_at, signal_data)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', datetime('now'), ?)
            """,
            (
                "t-risk-reconcile-3",
                "risk-reconcile",
                "risk-reconcile",
                "BTC",
                "long",
                100.0,
                1.0,
                2.0,
                json.dumps(
                    {
                        "pending_close_reconcile": True,
                        "pending_close_reason": "take_profit",
                        "exchange_stop_order_id": "101",
                    }
                ),
            ),
        )
        conn.execute(
            """
            INSERT INTO portfolio_positions
            (trade_id, asset, direction, strategy, strategy_id, risk_pct, entry_price, correlation_group, opened_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            """,
            (
                "t-risk-reconcile-3",
                "BTC",
                "long",
                "risk-reconcile",
                "risk-reconcile",
                0.01,
                100.0,
                "crypto_major",
            ),
        )

    cancelled: list[tuple[str, int, bool]] = []
    monkeypatch.setattr("forven.exchange.hyperliquid.get_positions", lambda testnet=True: {"positions": []})
    monkeypatch.setattr("forven.exchange.hyperliquid.get_open_orders", lambda testnet=True: [{"coin": "BTC", "oid": 101, "reduceOnly": True}])
    monkeypatch.setattr("forven.exchange.hyperliquid.get_all_mids", lambda testnet=True: {"BTC": 108.0})
    monkeypatch.setattr(
        "forven.exchange.hyperliquid.cancel_order",
        lambda asset, oid, testnet=True, protective_cleanup=False: (
            cancelled.append((asset, oid, testnet)) if protective_cleanup else None
        ) or {"ok": True},
    )
    monkeypatch.setattr(risk_mod, "log_activity", lambda *_args, **_kwargs: None)

    result = _reconcile_with_confirmed_empty_read()

    with get_db() as conn:
        trade = conn.execute(
            "SELECT status, exit_price, signal_data FROM trades WHERE id=?",
            ("t-risk-reconcile-3",),
        ).fetchone()

    assert result["synced"] is False
    assert trade["status"] == "CLOSED"
    signal_data = json.loads(trade["signal_data"])
    assert signal_data["close_reason"] == "pending_close_reconcile_confirmed"
    assert "pending_close_reconcile" not in signal_data
    assert cancelled == [("BTC", 101, True)]


@pytest.mark.parametrize("case", [
    "missing", "partial", "oversized", "duplicate", "before_entry", "future", "wrong_direction",
    "wrong_side", "malformed", "wrong_position", "shared", "reopened",
])
def test_flat_without_complete_lot_never_books_an_estimate(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    _insert_open_trade("ghost", asset="BTC", direction="long", entry_price=100, size=1)
    if case == "shared":
        _insert_open_trade("peer", asset="BTC", direction="long", entry_price=100, size=1)
    with get_db() as conn:
        conn.execute("""UPDATE trades SET opened_at='2020-01-01 00:00:00', fill_exit_price=98,
                         signal_exit_price=108, net_pnl_pct=0.3, fees_pct=0.02 WHERE id='ghost'""")
    fill = {"coin": "BTC", "dir": "Close Long", "px": "95", "sz": "1", "time": 1600000000001, "tid": 1}
    changes = {
        "partial": {"sz": "0.999"}, "oversized": {"sz": "1.1"}, "before_entry": {"time": 1000},
        "future": {"time": 9999999999999}, "wrong_direction": {"dir": "Close Short"},
        "wrong_side": {"side": "B"}, "malformed": {"px": "NaN"}, "wrong_position": {"startPosition": 2},
    }
    fills = [fill | changes.get(case, {})]
    if case == "missing":
        fills = []
    elif case == "duplicate":
        fills = [fill | {"sz": "0.5"}] * 2
    elif case == "reopened":
        fills = [fill | {"sz": "0.5"}, fill | {"dir": "Open Long", "time": 1600000000002, "tid": 2},
                 fill | {"sz": "0.5", "time": 1600000000003, "tid": 3}]
    monkeypatch.setattr("forven.exchange.hyperliquid.get_positions", lambda testnet=True: {"positions": []})
    monkeypatch.setattr("forven.exchange.hyperliquid.get_open_orders", lambda testnet=True: [])
    monkeypatch.setattr("forven.exchange.hyperliquid.get_all_mids", lambda testnet=True: {"BTC": 130.0})
    monkeypatch.setattr("forven.exchange.hyperliquid.get_user_fills", lambda *a, **kw: fills)
    monkeypatch.setattr(risk_mod, "log_activity", lambda *_args, **_kwargs: None)
    _reconcile_with_confirmed_empty_read()
    with get_db() as conn:
        trade = conn.execute("SELECT * FROM trades WHERE id='ghost'").fetchone()
    assert trade["status"] == "CLOSED"
    assert all(trade[k] is None for k in (
        "exit_price", "signal_exit_price", "fill_exit_price", "pnl_pct", "pnl_usd", "net_pnl_pct", "fees_pct",
    ))
    sd = json.loads(trade["signal_data"])
    assert sd["close_incomplete"] is True
    assert sd["unverified_exit_fill_price"] == 98
    assert sd["close_price_source"] == "unverified_exchange_exit"


def test_stale_flat_snapshot_cannot_settle_a_changed_lot(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert_open_trade("changed", asset="BTC", direction="short", entry_price=100, size=1)
    with get_db() as conn:
        trade = dict(conn.execute("SELECT * FROM trades WHERE id='changed'").fetchone())
        conn.execute("UPDATE trades SET size=2 WHERE id='changed'")
    monkeypatch.setattr("forven.exchange.hyperliquid.get_user_fills", lambda *a, **kw: [])
    assert risk_mod.settle_verified_flat_trade(
        trade, testnet=True, account_address=None, close_reason="reconcile_missing_on_exchange", unique_lot=True,
    ) is None
    with get_db() as conn:
        assert conn.execute("SELECT status FROM trades WHERE id='changed'").fetchone()["status"] == "OPEN"
