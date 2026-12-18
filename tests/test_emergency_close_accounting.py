"""Tests for Phase 2: emergency closure accounting & reconciliation metadata."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import db, live_netting as netting, scanner
from forven.exchange import hyperliquid as hl, risk
from forven.execution_results import extract_filled_order_ids
from tests.test_live_netting import FakeExchange, _row as _netting_row, ex  # noqa: F401


def _iso(minutes_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _fetch(trade_id: str) -> tuple[dict, dict]:
    with db.get_db() as conn:
        row = dict(conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone())
    return row, json.loads(row["signal_data"] or "{}")


def _insert_live(
    trade_id: str,
    *,
    asset: str = "BTC",
    direction: str = "long",
    size: float = 1.0,
    entry_price: float = 100.0,
    signal_exit_price: float | None = None,
    fill_exit_price: float | None = None,
    signal_data: dict | None = None,
    opened_at: str | None = None,
) -> None:
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO trades (
                   id, strategy, strategy_id, asset, direction, entry_price,
                   signal_entry_price, signal_exit_price, fill_exit_price,
                   size, leverage, status, execution_type, book, signal_data, opened_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1.0, 'OPEN', 'live', 'main', ?, ?)""",
            (
                trade_id,
                "strat",
                "strat",
                asset,
                direction,
                entry_price,
                entry_price,
                signal_exit_price,
                fill_exit_price,
                size,
                json.dumps(signal_data or {}),
                opened_at or _iso(120),
            ),
        )


def _positions(*entries: dict) -> dict:
    return {"positions": [{"type": "oneWay", "position": dict(e)} for e in entries]}


def test_extract_filled_order_ids_ignores_resting_booleans_and_blanks() -> None:
    assert extract_filled_order_ids(None) == []
    assert extract_filled_order_ids({"order_id": True, "oid": "  "}) == []
    assert extract_filled_order_ids(
        {"response": {"data": {"statuses": [{"resting": {"oid": 999}}]}}}
    ) == []
    assert extract_filled_order_ids(
        {
            "order_id": 101,
            "response": {
                "data": {
                    "statuses": [
                        {"filled": {"oid": 101}},
                        {"resting": {"oid": 202}},
                        {"filled": {"oid": "303"}},
                    ]
                }
            },
        }
    ) == ["101", "303"]


def test_disaster_stop_attaches_netting_metadata_and_fill_without_guessing_fees(
    ex: FakeExchange,  # noqa: F811
) -> None:
    _netting_row("T1", "S1", "long", 1.0, 190.0)
    _netting_row("T2", "S2", "short", 0.5, 215.0)
    ex.positions["SOL"] = 0.5
    netting.sweep()
    oid = next(iter(ex.stops))
    expected_fill = 190.0 * 0.995
    expected_account = netting._stop_account(True)
    assert expected_account
    ex.fire_stop(oid)

    assert netting.sweep()["disaster_fired"] == []
    assert netting.sweep()["disaster_fired"] == ["SOL"]

    for tid in ("T1", "T2"):
        row, sd = _fetch(tid)
        assert row["status"] == "CLOSED"
        assert row["exit_price"] == pytest.approx(expected_fill)
        assert row["fill_exit_price"] == pytest.approx(expected_fill)
        assert row["fees_pct"] is None
        assert row["net_pnl_pct"] is None
        assert sd["close_reason"] == "disaster_stop"
        assert sd["close_incomplete"] is False
        assert sd["netting"] is True
        assert sd["netting_disaster_stop"] is True
        assert sd["netting_account"] == expected_account
        assert sd["netting_close_account"] == expected_account
        assert sd["netting_close_mode"] == "disaster_stop"
        assert sd["exit_exchange_order_id"] == str(oid)


def test_kill_switch_netting_offset_marks_incomplete_with_no_fabricated_pnl(
    ex: FakeExchange,  # noqa: F811
) -> None:
    _netting_row("T1", "S1", "long", 1.0, 190.0)
    _netting_row("T2", "S2", "short", 1.0, 215.0)
    expected_account = netting._stop_account(True)
    assert expected_account

    closed = netting.close_offset_rows_after_flatten()
    assert sorted(closed) == ["T1", "T2"]

    for tid in ("T1", "T2"):
        row, sd = _fetch(tid)
        assert row["status"] == "CLOSED"
        assert row["exit_price"] is None
        assert row["fill_exit_price"] is None
        assert row["pnl_pct"] is None
        assert row["pnl_usd"] is None
        assert row["fees_pct"] is None
        assert row["net_pnl_pct"] is None
        assert sd["close_reason"] == "kill_switch"
        assert sd["close_price_source"] == "kill_switch_netting_offset"
        assert sd["close_incomplete"] is True
        assert sd["netting"] is True
        assert sd["netting_offset_close"] is True
        assert sd["netting_account"] == expected_account
        assert sd["netting_close_account"] == expected_account
        assert sd["netting_close_mode"] == "kill_switch_netting_offset"
        assert sd["exit_exchange_order_id"] is None
        assert sd["netting_offset_reference_price"] == pytest.approx(200.0)


def test_kill_switch_netting_offset_without_price_marks_missing_price(
    ex: FakeExchange,  # noqa: F811
) -> None:
    _netting_row("T1", "S1", "long", 1.0, 190.0)
    _netting_row("T2", "S2", "short", 1.0, 215.0)

    closed = netting.close_offset_rows_after_flatten(prices={})
    assert sorted(closed) == ["T1", "T2"]

    row, sd = _fetch("T1")
    assert row["exit_price"] is None
    assert sd["close_incomplete"] is True
    assert sd["close_price_source"] == "missing_price"
    assert "netting_offset_reference_price" not in sd


def test_kill_switch_close_forwards_order_id_fill_price_and_netting_meta(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert_live("KS1", asset="BTC", size=1.0, entry_price=100.0)
    monkeypatch.setattr(hl, "get_positions", lambda **_: _positions({"coin": "BTC", "szi": "1.0"}))
    monkeypatch.setattr(
        hl,
        "close_position",
        lambda *a, **k: {
            "status": "ok",
            "exit_price": 98.5,
            "filled_size": 1.0,
            "requested_size": 1.0,
            "response": {"data": {"statuses": [{"filled": {"oid": 777001, "totalSz": "1.0", "avgPx": "98.5"}}]}},
        },
    )
    monkeypatch.setattr(risk, "_live_netting_on", lambda: True)
    monkeypatch.setattr(netting, "_testnet", lambda: True)
    monkeypatch.setattr(netting, "_stop_account", lambda _t: "acct-hash-1")
    monkeypatch.setattr(netting, "close_offset_rows_after_flatten", lambda: [])
    monkeypatch.setattr(risk, "release", Mock())

    risk.close_all_positions()

    row, sd = _fetch("KS1")
    assert row["status"] == "CLOSED"
    assert row["exit_price"] == pytest.approx(98.5)
    assert row["fill_exit_price"] == pytest.approx(98.5)
    assert sd["exit_exchange_order_id"] == "777001"
    assert sd["netting_close_mode"] == "kill_switch_flatten"
    assert sd["netting_account"] == "acct-hash-1"
    assert sd["netting_close_account"] == "acct-hash-1"


def test_kill_switch_partial_retries_preserve_all_order_ids_and_weighted_fill(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert_live("KS-MULTI", asset="BTC", size=1.0, entry_price=100.0)
    monkeypatch.setattr(hl, "get_positions", lambda **_: _positions({"coin": "BTC", "szi": "1.0"}))
    monkeypatch.setattr(
        hl,
        "close_position",
        Mock(
            side_effect=[
                {"status": "ok", "exit_price": 100.0, "filled_size": 0.4, "requested_size": 1.0, "order_id": "11"},
                {"status": "ok", "exit_price": 110.0, "filled_size": 0.6, "requested_size": 0.6, "order_id": "22"},
            ]
        ),
    )
    monkeypatch.setattr(risk.time, "sleep", lambda *_: None)
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)
    monkeypatch.setattr(risk, "release", Mock())

    risk.close_all_positions()

    row, sd = _fetch("KS-MULTI")
    assert row["status"] == "CLOSED"
    assert row["exit_price"] == pytest.approx(106.0)
    assert row["fill_exit_price"] == pytest.approx(106.0)
    assert "exit_exchange_order_id" not in sd
    assert sd["exit_exchange_order_ids"] == ["11", "22"]


def test_kill_switch_pending_fallback_preserves_partial_order_id_and_fill(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert_live("KS-PART", asset="BTC", size=1.0, entry_price=100.0)
    monkeypatch.setattr(hl, "get_positions", lambda **_: _positions({"coin": "BTC", "szi": "1.0"}))
    monkeypatch.setattr(
        hl,
        "close_position",
        Mock(
            side_effect=[
                {"status": "ok", "exit_price": 99.0, "filled_size": 0.25, "requested_size": 1.0, "order_id": "555"},
                {"error": "rejected"},
                {"error": "rejected"},
            ]
        ),
    )
    monkeypatch.setattr(risk.time, "sleep", lambda *_: None)
    monkeypatch.setattr(risk, "_live_netting_on", lambda: False)

    risk.close_all_positions()

    row, sd = _fetch("KS-PART")
    assert row["status"] == "OPEN"
    assert sd["pending_close_reconcile"] is True
    assert sd["exit_exchange_order_id"] == "555"
    assert sd["kill_switch_partial_filled_size"] == pytest.approx(0.25)
    assert sd["kill_switch_partial_fill_price"] == pytest.approx(99.0)


@pytest.mark.parametrize("reason", ["kill_switch", "disaster_stop"])
def test_sweep_recovers_fill_price_and_order_id_for_flat_emergency_close(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, reason: str,
) -> None:
    _insert_live(
        f"SW-{reason}",
        asset="BTC",
        size=1.0,
        entry_price=100.0,
        signal_exit_price=None,
        signal_data={
            "pending_close_reconcile": True,
            "pending_close_reconcile_at": _iso(60),
            "pending_close_reason": reason,
        },
        opened_at=_iso(120),
    )
    fill_ts_ms = int((datetime.now(timezone.utc) - timedelta(minutes=55)).timestamp() * 1000)
    monkeypatch.setattr(hl, "get_positions", lambda **_: _positions())
    monkeypatch.setattr(
        hl,
        "get_user_fills",
        lambda *a, **k: [
            {
                "coin": "BTC",
                "dir": "Close Long",
                "px": "97.25",
                "sz": "1.0",
                "fee": "0.15",
                "closedPnl": "-2.75",
                "oid": 888999,
                "time": fill_ts_ms,
            }
        ],
    )

    summary = scanner.sweep_pending_close_reconcile()
    assert summary["results"][0]["outcome"] == "closed_locally_exchange_flat"

    row, sd = _fetch(f"SW-{reason}")
    assert row["status"] == "CLOSED"
    assert row["exit_price"] == pytest.approx(97.25)
    assert row["fill_exit_price"] == pytest.approx(97.25)
    assert sd["close_incomplete"] is False
    assert sd["close_price_source"] == "exchange_fill_ledger"
    assert sd["exit_recovered_from"] == "exchange_fill_ledger"
    assert sd["exit_exchange_order_id"] == "888999"
    assert sd["reconciled_close_reason"] == reason


def test_sweep_marks_flat_emergency_close_incomplete_when_no_fill_found(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert_live(
        "SW-NOFILL",
        asset="BTC",
        size=1.0,
        entry_price=100.0,
        signal_exit_price=95.0,  # stale request-time mid, NOT a confirmed fill
        signal_data={
            "pending_close_reconcile": True,
            "pending_close_reconcile_at": _iso(60),
            "pending_close_reason": "kill_switch",
        },
        opened_at=_iso(120),
    )
    monkeypatch.setattr(hl, "get_positions", lambda **_: _positions())
    monkeypatch.setattr(hl, "get_user_fills", lambda *a, **k: [])

    summary = scanner.sweep_pending_close_reconcile()
    assert summary["results"][0]["outcome"] == "closed_locally_exchange_flat"

    row, sd = _fetch("SW-NOFILL")
    assert row["status"] == "CLOSED"
    assert row["exit_price"] is None
    assert row["fill_exit_price"] is None
    assert row["pnl_pct"] is None
    assert row["net_pnl_pct"] is None
    assert sd["close_incomplete"] is True
    assert sd["reconciled_close_reason"] == "kill_switch"


def test_sweep_retry_emergency_close_attaches_order_id_and_rejects_limit_only_price(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert_live(
        "SW-RETRY-OK",
        asset="BTC",
        size=1.0,
        entry_price=100.0,
        signal_data={
            "pending_close_reconcile": True,
            "pending_close_reconcile_at": _iso(60),
            "pending_close_reason": "kill_switch",
        },
    )
    _insert_live(
        "SW-RETRY-LIMIT",
        asset="ETH",
        size=1.0,
        entry_price=2000.0,
        signal_data={
            "pending_close_reconcile": True,
            "pending_close_reconcile_at": _iso(60),
            "pending_close_reason": "kill_switch",
        },
    )
    monkeypatch.setattr(
        hl,
        "get_positions",
        lambda **_: _positions({"coin": "BTC", "szi": "1.0"}, {"coin": "ETH", "szi": "1.0"}),
    )

    def _close(asset: str, size: float, side: str, **kwargs: object) -> dict:
        if asset == "BTC":
            return {"status": "ok", "exit_price": 96.0, "order_id": "444"}
        return {"status": "ok", "close_price": 1940.0}  # aggressive IOC limit only, no fill price

    monkeypatch.setattr(hl, "close_position", _close)

    scanner.sweep_pending_close_reconcile()

    ok_row, ok_sd = _fetch("SW-RETRY-OK")
    assert ok_row["exit_price"] == pytest.approx(96.0)
    assert ok_row["fill_exit_price"] == pytest.approx(96.0)
    assert ok_sd["exit_exchange_order_id"] == "444"
    assert ok_sd["close_incomplete"] is False

    lim_row, lim_sd = _fetch("SW-RETRY-LIMIT")
    assert lim_row["status"] == "CLOSED"
    assert lim_row["exit_price"] is None
    assert lim_row["fill_exit_price"] is None
    assert lim_sd["close_incomplete"] is True
