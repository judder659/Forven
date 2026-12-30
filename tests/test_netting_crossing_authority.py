"""Only the original, still-offsetting book can authorize an IOC past flat."""

from types import SimpleNamespace
from typing import Any

import pytest

from forven import live_netting as netting, scanner
from forven.db import get_db, kv_set
from forven.exchange import hyperliquid as hl
from forven.trade_state import mark_trade_pending_close_reconcile
from tests.test_order_reconciliation_guards import (
    RateLimited,
    RecordingClose,
    _bind_wallet,
    _fill,
    _kernel_close,
    _read_marker,
    _strict_entry,
    adjustment as adjustment,
    direct as direct,
    recording_close as recording_close,
    shared_wallet as shared_wallet,
)

Adjustment = tuple[RecordingClose, dict[str, float]]


@pytest.mark.parametrize(
    "case",
    [
        "same", "same_after_retry", "same_with_carry", "same_cleared", "foreign_peer", "foreign_carry",
        "peer_changed_during_quote", "peer_claim_during_quote", "peer_replaced_during_quote",
        "peer_changed_after_retry", "position_changed_after_retry", "carry_changed_after_retry",
        "halt_after_retry", "halt_during_quote",
    ],
)
def test_crossing_rechecks_the_book_that_explains_the_opposite_exposure(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    rec, wallet = adjustment
    _bind_wallet()
    with get_db() as conn:
        conn.execute("UPDATE trades SET direction='short' WHERE id='M2'")
        if case == "foreign_peer":
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.netting_account','other') WHERE id='M2'")
        if case == "same_cleared":
            conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,
                         '$.pending_close_reconcile',0,'$.pending_close_reconcile_at','expired') WHERE id='M1'""")
    wallet["BTC"] = 0.0
    if "carry" in case:
        netting._set_carry("BTC", -0.125)
        wallet["BTC"] = -0.125
    if case == "foreign_carry":
        with get_db() as conn:
            conn.execute("UPDATE live_netting_carry_owner SET account='other'")
    sent: list[str] = []

    def change() -> None:
        if case.startswith("peer_changed"):
            with get_db() as conn:
                conn.execute("UPDATE trades SET size=1 WHERE id='M2'")
        elif case.startswith("peer_replaced"):
            with get_db() as conn:
                conn.execute("UPDATE trades SET strategy_id='new' WHERE id='M2'")
        elif case.startswith("peer_claim"):
            mark_trade_pending_close_reconcile("M2", close_reason="operator")
        elif case.startswith("position_changed"):
            wallet["BTC"] = -2.0
        elif case.startswith("carry_changed"):
            netting._set_carry("BTC", -0.25)
            wallet["BTC"] = -0.25
        elif case.startswith("halt"):
            kv_set("risk_state", {"kill_switch_active": True})

    def quote(testnet: bool) -> dict[str, float]:
        if case.endswith("_during_quote"):
            change()
        return {"BTC": 100}

    def submit(orders: list[dict]) -> dict:
        order, = orders
        assert not order["is_buy"] and not order["reduce_only"] and order["sz"] == 2
        sent.append(str(order["cloid"]))
        claim = _read_marker()[1]["pending_maker_close"]
        assert claim["client_id"] == sent[0] and claim["crossing_book"]
        if len(sent) == 1 and case.endswith("_after_retry"):
            change()
            raise RateLimited()
        wallet["BTC"] -= order["sz"]
        return _fill(order["sz"], cloid=sent[-1])

    monkeypatch.setattr(hl, "get_all_mids", quote)
    monkeypatch.setattr(rec, "bulk_orders", submit, raising=False)
    monkeypatch.setattr(netting, "after_fill", lambda *a, **kw: None)
    _kernel_close(_read_marker()[0], "stop_loss")
    row, signals = _read_marker()
    matched = case.startswith("same")
    assert len(sent) == int(matched) + int(case.endswith("_after_retry"))
    assert len(set(sent)) <= 1
    assert (row["status"] == "CLOSED") is matched
    assert "pending_maker_close" not in signals
    if matched:
        assert netting.book_net("BTC") + netting.carry("BTC") == wallet["BTC"]


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("case", ["same", "wallet", "peer", "claim", "position"])
def test_book_only_closes_revalidate_before_writing_carry(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch, case: str, side: str,
) -> None:
    rec, wallet = adjustment
    _bind_wallet()
    _strict_entry(rec.routed)
    with get_db() as conn:
        conn.execute("UPDATE trades SET size=.03 WHERE id='M1'")
        conn.execute("UPDATE trades SET direction=? WHERE id='M2'", (side,))
    wallet["BTC"] = 2.03 if side == "long" else -1.97

    def quote(testnet: bool) -> dict[str, float]:
        if case == "wallet":
            rec.routed = "book-b"
        if case == "peer":
            with get_db() as conn:
                conn.execute("UPDATE trades SET size=1 WHERE id='M2'")
        if case == "claim":
            mark_trade_pending_close_reconcile("M2", close_reason="operator")
        if case == "position":
            wallet["BTC"] = 0
        return {"BTC": 100}

    monkeypatch.setattr(hl, "get_all_mids", quote)
    monkeypatch.setattr(netting, "after_fill", lambda *a, **kw: None)
    monkeypatch.setattr(rec, "bulk_orders", lambda *a: pytest.fail("Unexpected crossing order"), raising=False)
    monkeypatch.setattr(rec, "order", lambda *a, **kw: pytest.fail("Unexpected reduction order"))
    _kernel_close(_read_marker()[0], "stop_loss")
    row, _ = _read_marker()
    assert row["status"] == ("CLOSED" if case == "same" else "OPEN")
    assert netting.carry("BTC") == (0.03 if case == "same" else 0)


@pytest.mark.parametrize("case", ["same", "foreign_submission", "removed_submission"])
def test_crossing_rechecks_the_strict_entry_of_the_other_strategy(
    adjustment: Adjustment, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    rec, wallet = adjustment
    _bind_wallet()
    _strict_entry(rec.routed)
    wallet["BTC"] = 0.0
    with get_db() as conn:
        conn.execute("UPDATE trades SET direction='short' WHERE id='M2'")
        row = dict(conn.execute("SELECT * FROM trades WHERE id='M2'").fetchone())
    sent: list[float] = []

    def quote(testnet: bool) -> dict[str, float]:
        if case == "foreign_submission":
            with get_db() as conn:
                conn.execute("UPDATE portfolio_strict_submissions SET account_tag='other' WHERE trade_id='M1'")
        if case == "removed_submission":
            with get_db() as conn:
                conn.execute("DELETE FROM portfolio_strict_submissions WHERE trade_id='M1'")
        return {"BTC": 100}

    def submit(orders: list[dict]) -> dict:
        order, = orders
        assert order["is_buy"] and not order["reduce_only"]
        sent.append(order["sz"])
        return _fill(order["sz"], cloid=str(order["cloid"]), side="B")

    monkeypatch.setattr(hl, "get_all_mids", quote)
    monkeypatch.setattr(rec, "bulk_orders", submit, raising=False)
    monkeypatch.setattr(netting, "after_fill", lambda *a, **kw: None)
    action = SimpleNamespace(recorded={"_row": row}, trade={"exit_reason": "stop_loss", "exit_price": 101})
    scanner._kernel_close_live_trade("S2", {"asset": "BTC"}, action)
    assert sent == ([2] if case == "same" else [])
    with get_db() as conn:
        assert (conn.execute("SELECT status FROM trades WHERE id='M2'").fetchone()[0] == "CLOSED") == (case == "same")


@pytest.mark.parametrize("case", ["same", "client_only", "missing", "conflicting", "conflicting_map", "recovery"])
def test_receipts_must_identify_one_order(
    direct: RecordingClose, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from tests.test_pool_owner import _terminal

    _strict_entry(direct.routed)
    submitted: list[str] = []

    def submit(*args: Any, **kwargs: Any) -> dict:
        submitted.append(str(kwargs["cloid"]))
        if case == "recovery":
            direct.status = _terminal("filled", 0)
            direct.status["order"]["order"]["cloid"] = submitted[0]
            direct.status["order"]["oid"] = 72
            raise TimeoutError("reply lost")
        result = _fill(2)
        detail = result["response"]["data"]["statuses"][0]["filled"]
        if case in {"client_only", "missing"}:
            del detail["oid"]
            if case == "client_only":
                detail["cloid"] = submitted[0]
        elif case == "conflicting_map":
            result["order_ids"] = {"exit": "72"}
        else:
            result["oid"] = 72 if case == "conflicting" else 91
        return result

    monkeypatch.setattr(direct, "order", submit)
    _kernel_close(_read_marker()[0], "stop_loss")
    if case == "recovery":
        _read_marker(age=True)
        scanner.sweep_pending_close_reconcile()
    row, data = _read_marker()
    assert len(submitted) == 1
    if case in {"same", "client_only"}:
        assert row["status"] == "CLOSED" and data["last_maker_close"]["client_id"] == submitted[0]
    else:
        assert row["status"] == "OPEN" and data["pending_maker_close"]["client_id"] == submitted[0]
        assert not [effect for effect in direct.calls if effect[0] == "retire"]
