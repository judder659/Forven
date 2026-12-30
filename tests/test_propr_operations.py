"""Propr challenge boundaries, reported performance and mirror exit recovery."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import db, propr_mirror as mirror, propr_scorecard as score
from tests.test_propr_scorecard import FakeVenue, JOINED, _entry_order, _fill, _insert_strategy, _insert_trade

NOW = datetime(2026, 9, 1, 12, tzinfo=timezone.utc)


def test_challenge_switch_preserves_distinct_histories_and_same_account_key_rotation(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = [(b"first", "account-one", "attempt-one")]
    venue = FakeVenue([{"id": "one", "accountId": "account-one"}], [])
    monkeypatch.setattr(score, "_scope", lambda: (identity[0], "manual", ()))
    monkeypatch.setattr(score, "_build_now", lambda: score.refresh_venue_ledger(venue))
    score.invalidate_scorecard()
    try:
        assert set(score.get_scorecard()["trades"]) == {"one"}
        identity[0] = (b"second", "account-two", "attempt-two")
        venue._trades = [{"id": "two", "accountId": "account-two"}]
        assert set(score.get_scorecard()["trades"]) == {"two"}
        identity[0] = (b"new-key", "account-one", "attempt-one")
        venue._trades = []
        assert set(score.get_scorecard()["trades"]) == {"one"}
    finally:
        score.invalidate_scorecard()


def test_legacy_ledger_imports_only_owned_rows_without_erasing_other_accounts(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = {"trades": {
        "old": {"id": "old", "accountId": "one"},
        "other": {"id": "other", "accountId": "two"},
        "unknown": {"id": "unknown"},
    }, "orders": {}}
    db.kv_set(score.LEDGER_KEY, original)
    monkeypatch.setattr(score, "_scope", lambda: ((b"fixture", "one", "a"), "manual", ()))
    monkeypatch.setattr(score, "_build_now", lambda: score.refresh_venue_ledger(FakeVenue([], [])))
    score.invalidate_scorecard()
    try:
        assert set(score.get_scorecard()["trades"]) == {"old"}
        assert db.kv_get(score.LEDGER_KEY) == original
    finally:
        score.invalidate_scorecard()


def test_daily_anchor_belongs_to_its_challenge_and_survives_switching_back(forven_db: Path) -> None:
    first = {"accountId": "acct-1", "attemptId": "first"}
    second = {"accountId": "acct-2", "attemptId": "second"}
    mirror._evaluate_halt(first, 10_000, NOW)
    other = mirror._evaluate_halt(second, 5_000, NOW)
    assert other["day_start_equity"] == 5_000 and not other["halted"]
    again = mirror._evaluate_halt(first, 9_700, NOW)
    assert again["day_start_equity"] == 10_000
    assert again["daily_loss"] == 300 and again["halted"]


def test_compare_only_matched_results_and_count_open_position_fees(forven_db: Path) -> None:
    _insert_strategy("S1", "paper")
    _insert_strategy("S2", "paper")
    for tid, status in (("a", "CLOSED"), ("b", "OPEN"), ("c", "OPEN")):
        _insert_trade(tid, "S2" if tid == "c" else "S1", status=status)

    class Holding(FakeVenue):
        def raw_positions(self) -> list[dict]:
            return [{"positionId": "c"}]

    venue = Holding([
        _fill("f1", "ca", "a", "close", 1, 110, pnl="10", fee="0"),
        _fill("f2", "cb", "b", "close", 1, 95, pnl="-5", fee="0"),
        _fill("f3", "oc", "c", "open", 1, 100, pnl="0", fee="0.25"),
    ], [_entry_order("o" + tid, tid, tid, 1, 100) for tid in ("a", "b", "c")])
    card = score.build_scorecard(venue, roster={"S1": JOINED}, state={}, starting_balance=5000, equity=5004.75)
    assert card["fidelity"] == {"trades": 1, "mirror_sum_r": 2.0, "source_sum_r": 2.0}
    assert card["account"]["trading_net_usd"] == 4.75
    assert card["account"]["other_usd"] == 0


def test_missing_position_id_cannot_link_unrelated_fills(forven_db: Path) -> None:
    _insert_strategy("S1", "paper")
    _insert_trade("a", "S1")
    venue = FakeVenue([_fill("f1", "other", None, "close", 1, 120, pnl="20", fee="0")],
                      [_entry_order("o", "a", None, 1, 100)])
    card = score.build_scorecard(venue, roster={"S1": JOINED}, state={}, starting_balance=None, equity=None)
    assert card["trades"] == []
    assert card["account"]["unattributed"]["realized_usd"] == 20


@pytest.mark.parametrize("missing", ["close", "fee", "realizedPnl"])
def test_flat_position_without_complete_fills_is_not_a_measured_loss(forven_db: Path, missing: str) -> None:
    _insert_strategy("S1", "paper")
    _insert_trade("A", "S1")
    open_fill = _fill("f1", "o1", "p", "open", 1, 100, fee="0.25")
    close_fill = _fill("f2", "o2", "p", "close", 1, 110, pnl="10", fee="0.25")
    fills = [open_fill]
    if missing != "close":
        fills.append({**close_fill, missing: None})
    venue = FakeVenue(fills, [_entry_order("o1", "A", "p", 1, 100)])
    card = score.build_scorecard(venue, roster={"S1": JOINED}, state={}, starting_balance=5000, equity=5009.5)
    trade = card["trades"][0]
    assert not trade["venue_open"] and trade["result_pending"]
    assert trade["r"] is None and trade["pnl_usd"] is None and "fills" in card["ledger_errors"]
    assert card["fidelity"]["trades"] == 0 and card["strategies"][0]["mirror"]["closed"] == 0
    assert card["account"]["trading_net_usd"] is None and card["account"]["other_usd"] is None
    venue._trades = [close_fill]
    final = score.build_scorecard(venue, roster={"S1": JOINED}, state={}, starting_balance=5000, equity=5009.5)
    assert final["trades"][0]["pnl_usd"] == 9.5 and not final["ledger_errors"]
    assert final["account"]["trading_net_usd"] == 9.5 and final["fidelity"]["trades"] == 1


def _leg(**overrides: object) -> dict:
    return {"status": "open", "asset": "BTC", "direction": "short", "quantity": 1.0,
            "stop_price": 110, "stop_order_id": "sl", "account_id": "acct", **overrides}


@pytest.mark.parametrize("receipt", [
    {}, {"exit_price": 100.0}, {"filled_size": 1}, {"exit_price": 0, "filled_size": 1},
    {"exit_price": 100.0, "filled_size": 2}, {"exit_price": 100.0, "filled_size": 0.1, "requested_size": 0.1},
    {"exit_price": 100.0, "filled_size": 1, "account_id": "foreign"},
    {"exit_price": float("nan"), "filled_size": 1},
])
def test_unverified_close_does_not_free_a_claim_or_cancel_protection(forven_db: Path, receipt: dict) -> None:
    venue = Mock()
    venue.normalize_asset.side_effect = str.upper
    venue.close_position.return_value = receipt
    entry = _leg()
    mirror._mirror_close(venue, "T1", entry, NOW, {"T1": entry})
    assert entry["status"] in {"open", "close_failed"}
    assert entry["quantity"] > 0
    venue.cancel_order.assert_not_called()


def test_shared_short_close_reads_signed_position_size_and_preserves_sibling(forven_db: Path) -> None:
    venue = Mock()
    venue.normalize_asset.side_effect = str.upper
    venue.position_side.return_value = "short"
    venue.raw_positions.return_value = [{"asset": "BTC", "szi": "-1.5"}]
    venue.list_orders.return_value = [{"orderId": "sl", "status": "cancelled"}]
    venue.cancel_order.return_value = {"cancelled": True, "order_id": "sl"}
    venue.close_position.return_value = {"exit_price": 100, "filled_size": 1, "requested_size": 1}
    state = {"T1": _leg(), "T2": _leg(quantity=0.5, stop_order_id="other")}
    mirror._mirror_close(venue, "T1", state["T1"], NOW, state)
    venue.close_position.assert_called_once_with("BTC", 1, "buy")
    assert state["T1"]["status"] == "closed"
    assert state["T2"]["status"] == "open"


def test_durable_close_intent_survives_lost_response_without_a_second_order(forven_db: Path) -> None:
    venue = Mock()
    venue.normalize_asset.side_effect = str.upper

    def lose_receipt(*args: object) -> None:
        assert mirror.get_state()["T1"]["close_pending"]["quantity"] == 1.0
        raise TimeoutError("sensitive response")

    venue.close_position.side_effect = lose_receipt
    entry = _leg()
    mirror._mirror_close(venue, "T1", entry, NOW, {"T1": entry})
    recovered = mirror.get_state()
    mirror._mirror_close(venue, "T1", recovered["T1"], NOW, recovered)
    venue.close_position.assert_called_once()
    venue.cancel_order.assert_not_called()
    assert recovered["T1"]["status"] == "open" and "sensitive" not in str(entry)


@pytest.mark.parametrize("filled", [0, 0.3, 1])
def test_close_recovery_binds_the_exact_order_and_books_only_its_final_fill(
    forven_db: Path, filled: float,
) -> None:
    venue = Mock()
    venue.normalize_asset.side_effect = str.upper
    venue.close_position.return_value = {"order_id": "exit"}
    venue.cancel_order.return_value = {"cancelled": True}
    entry = _leg()
    state = {"T1": entry}
    mirror._mirror_close(venue, "T1", entry, NOW, state)
    order = {"orderId": "exit", "accountId": "acct", "asset": "BTC", "side": "buy",
             "reduceOnly": True, "status": "cancelled", "cumulativeQuantity": str(filled),
             "averageFillPrice": "100" if filled else "0"}
    for change in ({"accountId": "other"}, {"side": "sell"}, {"reduceOnly": False}, {"status": "open"}):
        venue.get_order.return_value = {**order, **change}
        mirror._mirror_close(venue, "T1", entry, NOW, state)
        assert entry["status"] == "open" and entry["quantity"] == 1 and entry["close_pending"]
    venue.get_order.return_value = order
    mirror._mirror_close(venue, "T1", entry, NOW, state)
    venue.close_position.assert_called_once()
    assert "close_pending" not in entry
    if filled == 1:
        assert entry["status"] == "closed" and entry["exit_price"] == 100
        venue.cancel_order.assert_called_once_with("BTC", "sl")
    else:
        assert entry["status"] == "open" and entry["quantity"] == pytest.approx(1 - filled)
        venue.cancel_order.assert_not_called()


@pytest.mark.parametrize("rows", [
    None, {}, [None], [{"accountId": "foreign", "asset": "ETH", "quantity": 1}],
    [{"asset": "BTC", "quantity": 1, "szi": "2"}], [{"asset": "BTC", "quantity": True}],
    [{"asset": "ETH", "quantity": "NaN"}], [{"asset": "ETH", "quantity": 1}] * 2,
    [{"asset": "ETH", "base": "BTC", "quantity": 1}],
])
def test_bad_position_read_cannot_retire_a_live_leg(forven_db: Path, rows: object) -> None:
    venue = Mock()
    venue.normalize_asset.side_effect = str.upper
    venue.raw_positions.return_value = rows
    entry = _leg(venue_missing_ticks=mirror._VENUE_MISSING_TICKS - 1)
    summary = {}
    mirror._reconcile_unmanaged_positions(venue, {"T1": entry}, NOW, summary)
    assert entry["status"] == "open"
    venue.cancel_order.assert_not_called()
    assert summary["halted"]


def test_foreign_bracket_does_not_mark_a_leg_closed_or_cancel_its_other_stop(forven_db: Path) -> None:
    venue = Mock()
    venue.normalize_asset.side_effect = str.upper
    venue.list_orders.return_value = [{"orderId": "tp", "status": "filled", "accountId": "other"}]
    entry = _leg(take_profit_order_id="tp")
    mirror._retire_bracket_filled_legs(venue, {"T1": entry}, NOW, {})
    assert entry["status"] == "open" and entry["bracket_review"]
    venue.cancel_order.assert_not_called()


@pytest.mark.parametrize("receipt", [{}, {"cancelled": True, "order_id": "other"}, {"error": "sensitive"}])
def test_resize_only_replaces_a_proven_cancelled_bracket(forven_db: Path, receipt: dict) -> None:
    venue = Mock()
    venue.normalize_asset.side_effect = str.upper
    venue.cancel_order.return_value = receipt
    entry = _leg(take_profit_order_id="tp")
    mirror._resize_sibling_bracket(venue, "T1", entry, "take_profit_order_id", {}, 0.2)
    assert entry["bracket_resize_pending"] and entry["stop_order_id"] == "sl"
    assert "sensitive" not in str(entry)
    venue.place_protective_stop.assert_not_called()


def test_cancelled_stop_still_accounts_for_earlier_partial_fills_once(forven_db: Path) -> None:
    venue = Mock()
    venue.normalize_asset.side_effect = str.upper
    venue.list_orders.return_value = [
        {"orderId": "sl", "accountId": "acct", "status": "cancelled", "cumulativeQuantity": "0.25"}
    ]
    entry = _leg()
    for _ in range(2):
        mirror._retire_bracket_filled_legs(venue, {"T1": entry}, NOW, {})
        assert entry["status"] == "open" and entry["quantity"] == pytest.approx(0.75)
        assert entry["protection_warning"]
    venue.place_protective_stop.assert_not_called()


def test_retired_order_error_never_copies_venue_details_into_ledger(forven_db: Path) -> None:
    venue = Mock()
    venue.cancel_order.side_effect = RuntimeError("sensitive provider diagnostic")
    entry = _leg(status="closed")
    mirror._cancel_bracket_legs(venue, "BTC", entry, trade_id="T")
    assert entry["bracket_cancel_pending"] and "sensitive" not in str(entry)
