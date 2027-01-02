"""Offline ownership and interruption cases for legacy exits and netting activation."""

from collections.abc import Iterator
from typing import Any

import pytest

from forven import live_netting as netting, scanner
from forven.db import get_db, kv_get, kv_set
from forven.exchange import hyperliquid as hl, risk
from forven.exchange.entry_guard import account_tag
from forven.trade_state import mark_trade_pending_close_reconcile
from tests.test_order_reconciliation_guards import _fill, _strict_entry, direct as direct
from tests.test_pool_owner import (
    RecordingClose, _kernel_close, _read_marker, _terminal, recording_close as recording_close,
)

_QUANTIZE = hl.quantize_size


def _age_exit() -> None:
    mark_trade_pending_close_reconcile("M1", close_reason="kill_switch", close_price_source="kill_switch_close")
    _read_marker(age=True)


def _positions(size: float) -> dict:
    return {"positions": [{"coin": "BTC", "szi": str(size), "entryPx": "90"}] if size else []}


@pytest.mark.parametrize(
    "case", ["changed", "changed_flat", "while_reading", "during_history", "no_owner", "lot", "shared"],
)
def test_sweep_requires_original_wallet_and_lot(
    direct: RecordingClose, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    _strict_entry(direct.routed)
    _age_exit()
    if case in ("changed", "changed_flat", "no_owner"):
        direct.routed = "" if case == "no_owner" else "book-b"

    def positions(**kwargs: Any) -> dict:
        if case == "while_reading":
            direct.routed = "book-b"
        return _positions(0 if case in ("changed_flat", "during_history") else 2)

    def history(*args: Any, **kwargs: Any) -> None:
        direct.routed = "book-b"

    def change_lot() -> None:
        with get_db() as conn:
            if case == "lot":
                conn.execute("UPDATE trades SET size=1 WHERE id='M1'")
            else:
                conn.execute("""INSERT INTO trades(id,strategy,asset,direction,size,entry_price,status,execution_type)
                                VALUES('M2','S2','BTC','long',1,90,'OPEN','live')""")

    if case in ("lot", "shared"):
        monkeypatch.setattr(hl, "_install_monotonic_nonce", change_lot)
    monkeypatch.setattr(hl, "get_positions", positions)
    monkeypatch.setattr(risk, "_recover_exit_from_fills", history)
    monkeypatch.setattr(direct, "order", lambda *a, **kw: pytest.fail("Unowned order"))
    assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
    row, data = _read_marker()
    assert row["status"] == "OPEN" and data["pending_close_reconcile"]


@pytest.mark.parametrize("case", ["filled", "rejected", "lost", "other_user", "changed_after_send"])
def test_sweep_records_an_ioc_before_signing_and_holds_uncertainty(
    direct: RecordingClose, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    _strict_entry(direct.routed)
    _age_exit()
    attempts = []

    def submit(asset: str, buy: bool, size: float, limit: float, terms: dict, **kw: Any) -> dict:
        marker = _read_marker()[1]["pending_maker_close"]
        attempts.append(marker)
        assert marker["client_id"] == str(kw["cloid"]) and marker["account"] == account_tag("book-a")
        assert marker["limit_price"] == limit and marker["units"] == size == 2
        assert asset == "BTC" and not buy and kw["reduce_only"] and terms["limit"]["tif"] == "Ioc"
        if case == "lost":
            raise TimeoutError("Lost receipt")
        if case == "rejected":
            return {"status": "ok", "response": {"data": {"statuses": [{"error": "Order refused"}]}}}
        if case == "changed_after_send":
            with get_db() as conn:
                conn.execute("UPDATE trades SET strategy_id='different' WHERE id='M1'")
        return _fill(size, user="book-b" if case == "other_user" else "book-a")

    monkeypatch.setattr(hl, "get_positions", lambda **kw: _positions(2))
    monkeypatch.setattr(direct, "order", submit)
    summary = scanner.sweep_pending_close_reconcile()
    row, data = _read_marker()
    assert len(attempts) == 1
    if case == "filled":
        assert summary["resolved_count"] == 1 and row["status"] == "CLOSED" and row["fill_exit_price"] == 101
        assert data["exit_exchange_order_id"] == "91" and data["reconciled_close_reason"] == "kill_switch"
        assert ("retire", "BTC", False, None, {"832"}) in direct.calls
    elif case == "rejected":
        assert row["status"] == "OPEN" and data["pending_close_reconcile"]
        assert "pending_maker_close" not in data and data["last_maker_close"]["filled"] == 0
    else:
        assert summary["pending_count"] == 1 and row["status"] == "OPEN"
        assert data["pending_maker_close"] == attempts[0]
        assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
        assert len(attempts) == 1 and _read_marker()[1]["pending_maker_close"] == attempts[0]


@pytest.mark.parametrize("partial", [True, False])
@pytest.mark.parametrize("testnet", [True, False])
def test_late_sweep_receipt_credits_only_the_original_order(
    direct: RecordingClose, monkeypatch: pytest.MonkeyPatch, partial: bool, testnet: bool,
) -> None:
    if testnet:
        monkeypatch.setattr(hl, "resolve_configured_testnet", lambda *a, **kw: True)
        monkeypatch.setattr(scanner, "_resolve_hyperliquid_testnet", lambda: True)
        monkeypatch.setattr(hl, "_exchange_for_trading", lambda network, **kw: (direct, direct, direct.routed))
    _age_exit()
    attempts = []

    def submit(asset: str, buy: bool, size: float, limit: float, terms: dict, **kwargs: Any) -> dict:
        attempts.append((size, str(kwargs["cloid"])))
        if len(attempts) == 1:
            raise TimeoutError("Lost receipt")
        return _fill(size, oid=92, avgPx="103")

    monkeypatch.setattr(hl, "get_positions", lambda **kw: _positions(2 if not attempts else 1))
    monkeypatch.setattr(direct, "order", submit)
    assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
    direct.status = _terminal("canceled" if partial else "filled", 1 if partial else 0)
    order = direct.status["order"]["order"]
    order["cloid"] = "another-order"
    assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
    order["cloid"] = attempts[0][1]
    result = scanner.sweep_pending_close_reconcile()
    if partial:
        row, signals = _read_marker()
        assert result["pending_count"] == 1 and len(attempts) == 1
        assert row["size"] == 2 and signals["reconcile_remaining_size"] == 1
        # A legacy lot without strict preflight records is now bound to the
        # first wallet too. A matching balance elsewhere cannot settle it.
        direct.routed = "book-b"
        assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1 and len(attempts) == 1
        direct.routed = "book-a"
        result = scanner.sweep_pending_close_reconcile()
        assert attempts[1][1] != attempts[0][1]
    row, signals = _read_marker()
    assert result["resolved_count"] == 1 and row["status"] == "CLOSED"
    assert row["fill_exit_price"] == (102 if partial else 101)
    assert [size for size, _ in attempts] == ([2, 1] if partial else [2])
    if partial:
        assert signals["exit_exchange_order_ids"] == ["42", "92"]


def test_sweep_preserves_fractional_residual_and_rechecks_cleanup_owner(
    direct: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _age_exit()
    with get_db() as conn:
        conn.execute("""UPDATE trades SET size=0.3,signal_data=json_set(signal_data,
                        '$.kill_switch_partial_filled_size',0.1,'$.kill_switch_partial_fill_price',99)
                        WHERE id='M1'""")
    attempts = []

    def submit(asset: str, buy: bool, size: float, limit: float, terms: dict, **kwargs: Any) -> dict:
        attempts.append(size)
        return _fill(size, avgPx="102")

    monkeypatch.setattr(hl, "quantize_size", _QUANTIZE)
    monkeypatch.setattr(hl, "_get_sz_decimals", lambda url: {"BTC": 5})
    monkeypatch.setattr(hl, "get_positions", lambda **kw: _positions(0.2))
    monkeypatch.setattr(direct, "order", submit)
    release = scanner.release

    def switch_after_close(trade_id: str) -> None:
        release(trade_id)
        direct.routed = "book-b"

    monkeypatch.setattr(scanner, "release", switch_after_close)
    assert scanner.sweep_pending_close_reconcile()["resolved_count"] == 1
    assert attempts == [0.2] and _read_marker()[0]["fill_exit_price"] == pytest.approx(101)
    assert not [call for call in direct.calls if call[0] == "retire"]


@pytest.fixture
def takeover(direct: RecordingClose, monkeypatch: pytest.MonkeyPatch) -> Iterator[RecordingClose]:
    _strict_entry(direct.routed)
    monkeypatch.setattr(netting, "_schema_ready", [False])
    monkeypatch.setattr(netting, "exchange_positions", lambda *a, **kw: {"BTC": 2.0})
    monkeypatch.setattr(netting, "status", lambda: {})
    monkeypatch.setattr(netting, "_books_on", lambda: False)
    monkeypatch.setattr(netting, "_notify", lambda *a, **kw: None)
    kv_set(netting.SETTINGS_KV_KEY, {"live_netting_enabled": False})
    netting._invalidate_enabled()
    try:
        yield direct
    finally:
        netting._invalidate_enabled()


@pytest.mark.parametrize("case", ["matched", "moved", "pending", "changed_after_stop", "claim_after_stop", "reused_oid"])
def test_activation_only_retires_orders_after_a_verified_replacement(
    takeover: RecordingClose, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    rec = takeover
    attempts = []

    def lose_reply(*args: Any, **kwargs: Any) -> dict:
        raise TimeoutError("Lost original IOC")

    def place(*args: Any, **kwargs: Any) -> dict:
        attempts.append(("place", rec.routed))
        assert kwargs["expected_wallet"] == (False, account_tag("book-a"))
        if case == "changed_after_stop":
            rec.routed = "book-b"
        if case == "claim_after_stop":
            _kernel_close(_read_marker()[0], "stop_loss")
        return {"stop_order_id": "832" if case == "reused_oid" else "987"}

    def cancel(asset: str, oid: int, **kwargs: Any) -> dict:
        attempts.append(("cancel", rec.routed, oid))
        assert kwargs["expected_wallet"] == (False, account_tag("book-a"))
        return {"status": "ok"}

    monkeypatch.setattr(rec, "order", lose_reply)
    monkeypatch.setattr(hl, "place_protective_stop", place)
    monkeypatch.setattr(hl, "cancel_order", cancel)
    if case == "pending":
        _kernel_close(_read_marker()[0], "stop_loss")
    if case == "moved":
        rec.routed = "book-b"
    if case == "matched":
        result = netting.set_enabled(True)
        assert result["takeover"]["taken_over"] == ["M1"]
        assert attempts == [("place", "book-a"), ("cancel", "book-a", 832)]
        assert netting.enabled() and not _read_marker()[1]["exchange_stop_order_id"]
    else:
        with pytest.raises(ValueError):
            netting.set_enabled(True)
        data = _read_marker()[1]
        assert not netting.enabled() and not data.get("netting") and data["exchange_stop_order_id"] == "832"
        assert all(attempt[0] != "cancel" for attempt in attempts)
        if case in ("pending", "claim_after_stop"):
            assert data["pending_maker_close"]["account"] == account_tag("book-a")
        if case in ("moved", "pending"):
            assert not attempts


@pytest.mark.parametrize(
    "case", ["matched", "before_signing", "during_placement", "before_removal", "changed_lot", "filled", "other_user"],
)
def test_disaster_stop_keeps_original_protection_until_verified(
    takeover: RecordingClose, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """Exercise the real protective stop and cancellation adapters with a recording SDK."""
    rec = takeover
    posts = []

    def place(asset: str, buy: bool, size: float, limit: float, terms: dict, **kwargs: Any) -> dict:
        assert not buy and size == 2 and kwargs["reduce_only"] and terms["trigger"]["tpsl"] == "sl"
        posts.append((asset, rec.routed))
        resting = {"oid": 986 + len(posts)}
        if len(posts) == 2:
            if case == "during_placement":
                rec.routed = "book-b"
            if case == "changed_lot":
                mark_trade_pending_close_reconcile("M1", close_reason="operator")
            if case == "filled":
                return _fill(size, oid=988)
            if case == "other_user":
                resting["user"] = "book-b"
        return {"status": "ok", "response": {"data": {"statuses": [{"resting": resting}]}}}

    monkeypatch.setattr(rec, "order", place)
    assert netting.refresh_disaster_stop("BTC") == "placed"
    original = kv_get(netting._stop_receipt_key("BTC"))
    with get_db() as conn:
        if case == "before_removal":
            conn.execute("UPDATE trades SET status='CLOSED' WHERE id='M1'")
        else:
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.stop_loss',70) WHERE id='M1'")
    if case in ("before_signing", "before_removal"):
        monkeypatch.setattr(hl, "_install_monotonic_nonce", lambda: setattr(rec, "routed", "book-b"))
    result = netting.refresh_disaster_stop("BTC")
    receipt = kv_get(netting._stop_receipt_key("BTC"))
    if case == "matched":
        assert result == "placed" and receipt["oid"] == "988"
        assert ("cancel", "BTC", 987) in rec.calls
    else:
        assert result not in ("placed", "removed", "kept")
        assert original == receipt and netting._tracked_stops()["BTC"]["oid"] == "987"
        assert not [call for call in rec.calls if call[0] == "cancel"]
        assert posts == [("BTC", "book-a")] * (1 if case in ("before_signing", "before_removal") else 2)


def test_failed_takeover_rolls_back_only_the_new_replacement(
    takeover: RecordingClose, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with get_db() as conn:
        conn.execute("""INSERT INTO trades(id,strategy,asset,direction,size,entry_price,status,execution_type,signal_data)
                        VALUES('M2','S2','ETH','long',1,90,'OPEN','live',
                               '{"stop_loss":80,"exchange_stop_order_id":"833"}')""")
    cancels = []

    def cancel(coin: str, oid: int, **kwargs: Any) -> dict:
        cancels.append((coin, oid, kwargs["expected_wallet"]))
        return {"status": "ok"}

    def place(asset: str, *args: Any, **kwargs: Any) -> dict:
        return {"stop_order_id": "987"} if asset == "BTC" else {"error": "Stop refused"}

    monkeypatch.setattr(netting, "exchange_positions", lambda *a, **kw: {"BTC": 2, "ETH": 1})
    monkeypatch.setattr(hl, "place_protective_stop", place)
    monkeypatch.setattr(hl, "cancel_order", cancel)
    with pytest.raises(ValueError, match="ETH"):
        netting.set_enabled(True)
    assert cancels == [("BTC", 987, (False, account_tag("book-a")))]
    assert not netting.enabled() and not netting._tracked_stops()
    assert {row["signal_data"]["exchange_stop_order_id"] for row in netting.open_rows()} == {"832", "833"}
