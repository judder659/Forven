"""A lot-level close cannot release or overtake an account-wide emergency exit."""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from forven import scanner
from forven.db import get_db, kv_get
from forven.trade_state import close_trade_record, mark_trade_pending_close_reconcile
from tests.test_pool_owner import RecordingClose, _kernel_close, _read_marker, _terminal
from tests.test_pool_owner import recording_close as recording_close


def _emergency_hold() -> None:
    # Match the pre-mark written by risk.close_all_positions before its first
    # signed account-level order. There is no emergency fill to settle yet.
    now = datetime.now(timezone.utc).isoformat()
    marked = mark_trade_pending_close_reconcile(
        "M1", close_reason="kill_switch", close_price_source="kill_switch_close",
        requested_at=now, extra_signal_data={"kill_switch_close_preclose_marked_at": now},
    )
    assert marked and marked["updated"]


def _assert_held(rec: RecordingClose) -> dict:
    row, signal = _read_marker()
    assert row["status"] == "OPEN" and row["size"] == 2
    assert signal["pending_close_reconcile"] and signal["pending_close_reason"] == "kill_switch"
    assert signal["pending_close_price_source"] == "kill_switch_close"
    assert signal["kill_switch_close_preclose_marked_at"]
    assert signal["exchange_stop_order_id"] == "832" and not signal.get("partial_closes")
    assert not [call for call in rec.calls if call[0] == "retire"]
    with get_db() as conn:
        assert conn.execute("SELECT 1 FROM portfolio_positions WHERE trade_id='M1'").fetchone()
        assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1
    return signal["pending_maker_close"]


@pytest.mark.parametrize("remaining", [2., 1.])
def test_new_emergency_holds_queued_maker_fallback(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch, remaining: float,
) -> None:
    rec = recording_close
    rec.status = _terminal("canceled", remaining)
    lookup = rec.query_order_by_oid

    def during_lookup(address: str, oid: int) -> dict | None:
        _emergency_hold()
        return lookup(address, oid)

    monkeypatch.setattr(rec, "query_order_by_oid", during_lookup)
    assert rec.close()["execution_mode"] == "maker_unconfirmed"
    assert [call[0] for call in rec.calls if call[0] in ("Alo", "Ioc")] == ["Alo"]
    claim = _assert_held(rec)
    assert claim["phase"] == "maker" and claim["oid"] == 42


@pytest.mark.parametrize("reply", ["withheld", "rejected", "partial", "filled"])
def test_direct_ioc_cannot_release_an_emergency_hold_during_submission(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch, reply: str,
) -> None:
    from forven.exchange import hyperliquid as hl

    rec = recording_close
    order = rec.order

    def interrupted(*args: Any, **kwargs: Any) -> dict:
        response = order(*args, **kwargs)
        _emergency_hold()
        if reply == "rejected":
            response["response"]["data"]["statuses"] = [{"error": "order refused"}]
        elif reply == "partial":
            response["response"]["data"]["statuses"][0]["filled"]["totalSz"] = "1"
        return response

    if reply == "withheld":
        # Enter the signing queue with a valid claim and lose ownership
        # before the first SDK call. There is no unfilled claim to free now.
        monkeypatch.setattr(hl, "_install_monotonic_nonce", _emergency_hold)
    else:
        monkeypatch.setattr(rec, "order", interrupted)
    result = scanner._execute_direct("close", "M1", "S", "BTC", "long", 2, 101, close_reason="stop_loss")
    assert result["_close_reconcile_state"] == "pending"
    assert _assert_held(rec)["phase"] == "ioc"
    assert _read_marker()[0]["fill_exit_price"] is None
    assert len([call for call in rec.calls if call[0] == "Ioc"]) == (0 if reply == "withheld" else 1)


@pytest.mark.parametrize("phase", ["maker", "ioc"])
@pytest.mark.parametrize("remaining", [0., 1., 2.], ids=["filled", "partial", "unfilled"])
def test_reconcile_does_not_cancel_a_newer_emergency_hold(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch, phase: str, remaining: float,
) -> None:
    rec = recording_close
    order = rec.order

    def lose_reply(*args: Any, **kwargs: Any) -> dict:
        order(*args, **kwargs)
        raise TimeoutError("original response lost")

    monkeypatch.setattr(rec, "order", lose_reply)
    _kernel_close(_read_marker()[0], "signal" if phase == "maker" else "stop_loss")
    claim = _read_marker(age=True)[1]["pending_maker_close"]
    assert claim["phase"] == phase
    rec.status = _terminal("canceled" if remaining else "filled", remaining)
    rec.status["order"]["order"]["cloid"] = claim["client_id"]
    lookup = rec.query_order_by_cloid

    def during_lookup(address: str, client: object) -> dict | None:
        _emergency_hold()
        return lookup(address, client)

    monkeypatch.setattr(rec, "query_order_by_cloid", during_lookup)
    assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
    assert _assert_held(rec) == claim
    # A restarted worker reads the emergency hold in its initial snapshot.
    # Even a matching snapshot cannot transfer ownership back to that worker.
    monkeypatch.setattr(rec, "query_order_by_cloid", lookup)
    _read_marker(age=True)
    assert scanner.sweep_pending_close_reconcile()["pending_count"] == 1
    assert _assert_held(rec) == claim
    assert len([call for call in rec.calls if call[0] in ("Alo", "Ioc")]) == 1
    assert _read_marker()[0]["fill_exit_price"] is None


@pytest.mark.parametrize("source", ["kernel", "legacy", "queued"])
@pytest.mark.parametrize("emergency", ["kill_switch", "disaster_stop"])
def test_emergency_between_fill_and_finalization_keeps_protection_and_accepts_its_receipt(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch, source: str, emergency: str,
) -> None:
    rec = recording_close
    rec.status = _terminal("filled", 0)
    rec.status["order"]["order"].update(fee="0.02", feeToken="USDC")
    order = rec.order

    def add_fee(*args: Any, **kwargs: Any) -> dict:
        reply = order(*args, **kwargs)
        first = reply["response"]["data"]["statuses"][0]
        if "filled" in first:
            first["filled"].update(oid=42, fee="0.02", feeToken="USDC")
        return reply

    monkeypatch.setattr(rec, "order", add_fee)
    before = kv_get("pending_post_mortems")
    release = Mock()
    monkeypatch.setattr(scanner, "release", release)
    monkeypatch.setattr(scanner, "_get_account_equity", lambda: 10_000.)
    monkeypatch.setattr(scanner, "_paper_test_local_execution_for", lambda strat: False)

    def before_finalization(*args: Any, **kwargs: Any) -> dict | None:
        assert kwargs["close_price_source"] == "scanner_signal"
        assert _read_marker()[0]["fill_exit_price"] in (100., 101.)
        _emergency_hold()
        return close_trade_record(*args, **kwargs)

    monkeypatch.setattr(scanner, "close_trade_record", before_finalization)
    if source == "kernel":
        action = SimpleNamespace(recorded={"_row": _read_marker()[0]}, trade={"exit_reason": "signal", "exit_price": 101})
        result = scanner._kernel_close_live_trade("S", {"asset": "BTC"}, action)
        assert result and "pending" in result
    elif source == "legacy":
        actions = scanner.manage_positions(
            "S", {"asset": "BTC", "params": {}}, {"price": 101., "exit_signal": True}, account_equity=10_000.,
        )
        assert any("PENDING close" in action for action in actions), actions
    else:
        outcome = scanner.execute_trade_intent({
            "action": "close", "trade_id": "M1", "strategy_id": "S", "asset": "BTC",
            "size": 2, "side": "long", "price": 101., "close_reason": "stop_loss",
        })
        assert not outcome["ok"] and outcome["pending_close_reconcile"]
    claim = _assert_held(rec)
    release.assert_not_called()
    assert kv_get("pending_post_mortems") == before
    # A stale attempt cannot replace the emergency marker with an ordinary timeout.
    stale = mark_trade_pending_close_reconcile("M1", close_reason="signal", close_price_source="scanner_signal")
    assert stale and not stale["updated"] and _assert_held(rec) == claim
    # The account-level owner still has an independent confirmed exit.
    verified = close_trade_record(
        "M1", exit_price=81, fill_exit_price=81, close_reason=emergency,
        close_price_source="kill_switch_close" if emergency == "kill_switch" else "netting_disaster_stop",
        extra_signal_data={"exit_exchange_order_id": "99"},
    )
    assert verified and verified["updated"] and verified["exit_price"] == 81
    row, signal = _read_marker()
    assert row["status"] == "CLOSED" and row["exit_price"] == row["fill_exit_price"] == 81
    assert row["signal_exit_price"] == 81 and row["exit_slippage_bps"] is None and row["exit_lag_bps"] is None
    assert row["pnl_usd"] == -18 and signal["close_reason"] == emergency
    assert signal["exit_exchange_order_id"] == "99" and "exit_exchange_client_order_id" not in signal
    assert "exit_fee_usd" not in signal and "maker_close_legs" not in signal
    prior = signal["last_maker_close"]
    assert all(prior.get(k) == value for k, value in claim.items())
    assert prior["exit_fee_usd"] == .02 and prior["maker_close_legs"][0]["oid"] == 42
    assert not signal.get("pending_close_reconcile")
    assert "pending_maker_close" not in signal


@pytest.mark.parametrize("winner", ["emergency_fill", "replacement_claim"])
def test_late_scanner_finalizer_cannot_spend_another_close(
    recording_close: RecordingClose, monkeypatch: pytest.MonkeyPatch, winner: str,
) -> None:
    rec = recording_close
    release = Mock()
    monkeypatch.setattr(scanner, "release", release)
    before = kv_get("pending_post_mortems")

    def superseded(*args: Any, **kwargs: Any) -> dict | None:
        assert _read_marker()[0]["fill_exit_price"] == 100
        if winner == "emergency_fill":
            _emergency_hold()
            closed = close_trade_record(
                "M1", exit_price=83, fill_exit_price=83, close_reason="kill_switch", close_price_source="kill_switch_close",
            )
            assert closed and closed["updated"]
        else:
            with get_db() as conn:
                conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,
                    '$.pending_maker_close.client_id', 'replacement') WHERE id='M1'""")
        return close_trade_record(*args, **kwargs)

    monkeypatch.setattr(scanner, "close_trade_record", superseded)
    _kernel_close(_read_marker()[0], "stop_loss")
    release.assert_not_called()
    assert not [c for c in rec.calls if c[0] == "retire"]
    assert kv_get("pending_post_mortems") == before
    row, signal = _read_marker()
    if winner == "emergency_fill":
        assert row["status"] == "CLOSED" and row["fill_exit_price"] == 83 and row["pnl_usd"] == -14
        assert signal["close_reason"] == "kill_switch" and row["net_pnl_pct"] is None
    else:
        assert row["status"] == "OPEN" and signal["pending_maker_close"]["client_id"] == "replacement"


def test_emergency_label_alone_does_not_settle_an_unconfirmed_close(recording_close: RecordingClose) -> None:
    rec = recording_close
    rec.submission_error = TimeoutError("lost maker reply")
    assert rec.close()["execution_mode"] == "maker_unconfirmed"
    _emergency_hold()
    claim = _assert_held(rec)
    for price, incomplete in ((None, False), (True, False), (float("nan"), False), (0., False), (81., True)):
        assert close_trade_record(
            "M1", exit_price=81, fill_exit_price=price, close_incomplete=incomplete,
            close_reason="kill_switch", close_price_source="kill_switch_close",
        ) is None
        assert _assert_held(rec) == claim
