"""A shared wallet pays once even when strategies trade in opposite directions."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from forven.netted_costs import reconcile

_BASE = datetime(2025, 3, 1, tzinfo=timezone.utc)


def _time(minute: int) -> int:
    return int((_BASE + timedelta(minutes=minute)).timestamp() * 1000)


def _trade(i: int = 1, size: float = 1, start: int = 10, end: int | None = 80) -> dict:
    sd = {"netting": True, "netting_account": "account-A", "entry_exchange_order_id": str(i * 10)}
    if end is not None:
        sd.update(exit_exchange_order_id=str(i * 10 + 1), netting_close_account="account-A",
                  netting_close_mode="reduce")
    return {
        "id": f"L{i}", "asset": "ETH", "direction": "LONG" if size > 0 else "SHORT",
        "execution_type": "live", "status": "CLOSED" if end is not None else "OPEN",
        "size": abs(size), "signal_data": sd,
        "fill_entry_price": 100, "fill_exit_price": 110 if end is not None else None,
        "opened_at": (_BASE + timedelta(minutes=start)).isoformat(),
        "closed_at": (_BASE + timedelta(minutes=end)).isoformat() if end is not None else None,
    }


def _fills(trade: dict) -> list[dict]:
    rows = []
    for leg, time_key in (("entry", "opened_at"), ("exit", "closed_at")):
        if not trade[time_key]:
            continue
        oid = int(trade["signal_data"][f"{leg}_exchange_order_id"])
        buy = (trade["direction"] == "LONG") == (leg == "entry")
        rows.append({
            "coin": trade["asset"], "oid": oid, "tid": oid * 100, "side": "B" if buy else "A",
            "time": int(datetime.fromisoformat(trade[time_key]).timestamp() * 1000),
            "sz": str(trade["size"]), "px": str(trade[f"fill_{leg}_price"]), "feeToken": "USDC",
            "fee": "0.03", "builderFee": "0.02", "closedPnl": "99999",
        })
    return rows


def _payment(minute: int = 60, net: float = 1, credited: float = -0.1) -> dict:
    return {"time": _time(minute) + 68,
            "delta": {"type": "funding", "coin": "ETH", "szi": str(net),
                      "usdc": str(credited), "fundingRate": "0.001"}}


@pytest.mark.parametrize("a,b", [(1, 3), (3, -1), (1, -3), (-3, -1), (0.1, 0.2)])
def test_signed_shares_recombine_to_one_payment(a: float, b: float) -> None:
    book = [_trade(1, a), _trade(2, b)]
    fills = _fills(book[1]) + _fills(book[0])
    total = round(a + b, 8)
    funding = [_payment(60, total, -0.1 * total)]
    book[0]["signal_data"]["netting_close_mode"] = "through_zero"
    book[1]["signal_data"] = json.dumps(book[1]["signal_data"])
    original = deepcopy((book, fills, funding))
    rows = [reconcile(t, book, fills, funding) for t in book]
    assert all(r["ok"] and r["settlements"] == 1 for r in rows)
    assert [r["funding_usd"] for r in rows] == pytest.approx([0.1 * a, 0.1 * b])
    assert sum(r["funding_usd"] for r in rows) == pytest.approx(0.1 * total)
    assert sum(r["net_usd"] for r in rows) == pytest.approx(10 * total - 0.12 - 0.1 * total)
    assert original == (book, fills, funding)


def test_interleaved_trades_and_direction_reversal() -> None:
    trade = _trade(end=230)
    book = [trade, _trade(2, 2, 80, 130), _trade(3, -2, 160, None)]
    payments = [_payment(180, -1, 0.3), _payment(60, 1, -0.1), _payment(120, 3, -0.6)]
    all_fills = [fill for row in book for fill in _fills(row)]
    assert reconcile(trade, book, _fills(trade), payments)["reason"] == "missing_fills"
    result = reconcile(trade, book, all_fills, payments)
    assert result == {"ok": True, "fees_usd": 0.06, "funding_usd": 0.6, "net_usd": 9.34, "settlements": 3}


def test_splits_rebates_and_vwap_rounding() -> None:
    trade = _trade(size=3, end=45)
    first, last = _fills(trade)
    first.update(sz="1", fee="-0.005")
    second = {**first, "tid": 1001, "px": "101", "sz": "2", "fee": "0.02", "time": first["time"] + 20}
    trade["fill_entry_price"] = 100.66666667
    trade["opened_at"] = "2025-03-01T01:10:00+01:00"
    result = reconcile(trade, [trade], [last, second, first], [])
    assert result == {"ok": True, "fees_usd": 0.045, "funding_usd": 0, "net_usd": 27.955, "settlements": 0}
    trade["fill_entry_price"] = 100.66
    assert not reconcile(trade, [trade], [first, second, last], [])["ok"]
    # A fixed rounding allowance alone would accept a 1% deviation here.
    first["px"] = second["px"] = "0.000001"
    trade["fill_entry_price"] = 0.00000101
    assert not reconcile(trade, [trade], [first, second, last], [])["ok"]


def test_multi_fill_accepts_five_sig_fig_exchange_avg_px_rounding() -> None:
    trade = _trade(size=-83, end=45)
    trade["asset"] = "ADA"
    trade["fill_entry_price"] = 0.12757
    trade["fill_exit_price"] = 0.12937
    entry_fill, exit_a = _fills(trade)
    exit_a.update(sz="82.0", px="0.12937", fee="0.004582")
    exit_b = {**exit_a, "tid": exit_a["tid"] + 1, "sz": "1.0", "px": "0.12938", "fee": "0.000055"}
    result = reconcile(trade, [trade], [entry_fill, exit_a, exit_b], [])
    assert result["ok"] is True
    # Actual cash flows come from constituent fills (82 * 0.12937 + 1 * 0.12938), not rounded avgPx.
    expected_gross = (0.12757 * 83.0) - (0.12937 * 82.0 + 0.12938 * 1.0)
    expected_fees = 0.03 + 0.004582 + 0.000055
    assert result["net_usd"] == pytest.approx(expected_gross - expected_fees)
    # Off by a full 5th-sig-fig ULP (beyond half-ULP rounding) still fails closed.
    trade["fill_exit_price"] = 0.12938
    assert reconcile(trade, [trade], [entry_fill, exit_a, exit_b], []) == {"ok": False, "reason": "price_mismatch"}


def test_other_assets_and_payments_outside_window_do_not_count() -> None:
    trade = _trade(start=70, end=80)
    payments = [_payment(60), _payment(120), {"delta": {"coin": "BTC"}}]
    fills = _fills(trade) + [{"coin": "BTC", "oid": 20}]
    assert reconcile(trade, [trade, {"asset": "BTC"}], fills, payments)["settlements"] == 0
    assert not reconcile(trade, [trade], fills, [_payment(75)])["ok"]


def test_use_actual_times_for_peer_at_funding_boundary() -> None:
    trade, peer = _trade(), _trade(2, size=2, start=59, end=None)
    fills = _fills(trade)
    other = _fills(peer)[0]
    payment = _payment()
    other["time"] = payment["time"] + 1
    assert reconcile(trade, [peer, trade], [*fills, other], [payment])["ok"]
    assert not reconcile(trade, [peer, trade], fills, [payment])["ok"]
    other["time"] -= 1
    assert not reconcile(trade, [peer, trade], [*fills, other], [payment])["ok"]
    other["time"] -= 1
    assert not reconcile(trade, [peer, trade], [*fills, other], [payment])["ok"]
    assert reconcile(trade, [peer, trade], [*fills, other], [_payment(60, 3, -0.3)])["ok"]


@pytest.mark.parametrize("changes", [
    {"coin": "BTC"}, {"side": "A"}, {"feeToken": "ETH"}, {"feeToken": None},
    {"fee": "-inf"}, {"fee": True}, {"px": "NaN"}, {"px": 101}, {"px": 0}, {"sz": 0.99},
    {"sz": -1}, {"sz": "NaN"}, {"time": _time(30)}, {"time": _time(11) / 1000},
    {"tid": None}, {"oid": 99}, {"oid": True}, {"oid": "invalid"},
])
def test_unsupported_or_inconsistent_entry(changes: dict) -> None:
    trade = _trade()
    fills = _fills(trade)
    fills[0].update(changes)
    assert reconcile(trade, [trade], fills, [_payment()])["ok"] is False


@pytest.mark.parametrize("changes", [
    {"coin": "BTC"}, {"szi": "2"}, {"szi": "-1"}, {"szi": "nan"}, {"szi": 0},
    {"usdc": "inf"}, {"usdc": "0.1"}, {"usdc": None}, {"usdc": False}, {"fundingRate": "nan"},
    {"fundingRate": "-0.001"}, {"type": "deposit"},
])
def test_funding_must_be_consistent_with_position_and_sign(changes: dict) -> None:
    trade, payment = _trade(), _payment()
    payment["delta"].update(changes)
    assert not reconcile(trade, [trade], _fills(trade), [payment])["ok"]


@pytest.mark.parametrize("changes", [
    {"netting": False}, {"netting_account": ""}, {"netting_close_account": "switched"},
    {"partial_close": True}, {"netting_fill_price_estimated": True}, {"pending_open_reconcile": True},
    {"pending_close_reconcile": True}, {"netting_close_mode": "books_only"}, {"netting_close_mode": "carry_sent"},
    {"netting_under_minimum_close": True}, {"netting_unbacked_close": True}, {"close_incomplete": True},
    {"entry_exchange_order_id": None}, {"exit_exchange_order_id": "10"}, {"entry_exchange_order_id": ""},
    {"entry_finalization_state": "order_pending"}, {"fill_persistence_failed": True}, {"filled_size": 2},
    {"netting_ambiguous_order": True}, {"fill_price_unknown": True},
])
def test_uncertain_local_fills_cannot_earn_progress(changes: dict) -> None:
    trade = _trade()
    fills = _fills(trade)
    trade["signal_data"].update(changes)
    assert not reconcile(trade, [trade], fills, [_payment()])["ok"]


def test_missing_duplicate_or_unrelated_fills_and_funding() -> None:
    trade = _trade()
    first, last = _fills(trade)
    payment = _payment()
    for fills in ([], [first], [last], [first, first, last], [first, {**last, "tid": first["tid"]}]):
        assert not reconcile(trade, [trade], fills, [payment])["ok"]
    for funding in ([], [payment, payment], [payment, {**payment, "time": payment["time"] + 1}],
                    [_payment(65)], [_payment(120)]):
        assert not reconcile(trade, [trade], [first, last], funding)["ok"]
    peer = _trade(2, -1)
    for funding in ([], [payment], [_payment(60, 0, 0)]):
        assert not reconcile(trade, [trade, peer], [first, last], funding)["ok"]


def test_flat_wallet_proven_by_fills_and_preexisting_peer() -> None:
    trade = _trade(size=0.00023, start=1, end=34 * 60 + 12)
    peer = _trade(2, -0.00023, start=-1200, end=None)
    first, last = _fills(trade)
    first["startPosition"], last["startPosition"] = "-0.00023", "0.0"
    result = reconcile(trade, [peer, trade], [last, first], [])
    assert result["ok"] and result["funding_usd"] == 0 and result["settlements"] == 0
    assert result["fees_usd"] == pytest.approx(0.06)
    assert not reconcile(trade, [trade], [first, last], [])["ok"]
    assert not reconcile(trade, [peer, trade], [first, last], [_payment()])["ok"]


def test_partially_flat_wallet_counts_only_real_payments_and_orders_split_exit() -> None:
    trade = _trade(size=-83, start=3, end=16 * 60 + 2)
    peer = _trade(2, 83, start=8 * 60 + 4, end=None)
    first, last = _fills(trade)
    hedge = _fills(peer)[0]
    first["startPosition"], hedge["startPosition"] = "0", "-83"
    last.update(startPosition="0", sz="82")
    split = {**last, "tid": last["tid"] + 1, "startPosition": "82", "sz": "1"}
    fills = [split, hedge, last, first]
    payments = [_payment(hour * 60, -83, 0.05) for hour in range(1, 9)]
    result = reconcile(trade, [trade, peer], fills, payments)
    assert result["ok"] and result["settlements"] == 8
    assert result["funding_usd"] == pytest.approx(-0.4)
    assert reconcile(trade, [trade, peer], fills, payments[:-1])["reason"] == "missing_settlements"
    split["startPosition"] = "81"
    assert not reconcile(trade, [trade, peer], fills, payments)["ok"]


@pytest.mark.parametrize("fault", ["unknown", "missing", "wrong_before", "wrong_after", "ambiguous", "nonzero"])
def test_missing_funding_needs_independent_flat_evidence(fault: str) -> None:
    trade = _trade()
    peer = _trade(2, -1, start=1, end=None)
    first, last = _fills(trade)
    first["startPosition"], last["startPosition"] = "-1", "0"
    fills = [first, last]
    if fault == "unknown":
        fills.append({**first, "time": _time(50), "oid": 999, "tid": 999, "startPosition": "0"})
    elif fault == "missing":
        last.pop("startPosition")
    elif fault == "wrong_before":
        first["startPosition"] = "0"
    elif fault == "wrong_after":
        last["startPosition"] = "1"
    elif fault == "ambiguous":
        trade["closed_at"] = (_BASE + timedelta(minutes=60, seconds=20)).isoformat()
        last["time"] = _time(60) + 20_000
    elif fault == "nonzero":
        first["startPosition"], last["startPosition"] = "0", "1"
    assert not reconcile(trade, [peer, trade], fills, [])["ok"]


def test_no_reuse_of_order_and_no_unknown_or_conflicting_book_rows() -> None:
    trade, peer = _trade(), _trade(2)
    payments = [_payment(60, 2, -0.2)]
    for book in ([], [peer], [trade, trade], [trade, {**trade, "id": "L2"}], [{**trade, "size": 2}, peer]):
        assert not reconcile(trade, book, _fills(trade), payments)["ok"]
    for account in (None, "account-B"):
        peer["signal_data"].update(netting_account=account, netting_close_account=account)
        assert not reconcile(trade, [trade, peer], _fills(trade), payments)["ok"]


@pytest.mark.parametrize("field,value", [
    ("fill_exit_price", None), ("fill_entry_price", 0),
    ("direction", "sideways"), ("opened_at", "2025-03-01"), ("opened_at", None), ("execution_type", "paper"),
    ("closed_at", "2025-03-01T00:01:00"), ("status", "OPEN"), ("size", "1_0"),
    ("signal_data", "not JSON"), ("signal_data", "[]"),
])
def test_conflicting_or_incomplete_ledger(field: str, value: object) -> None:
    trade = _trade()
    fills = _fills(trade)
    trade[field] = value
    assert not reconcile(trade, [trade], fills, [_payment()])["ok"]


def test_peer_outside_requested_fill_window_and_negative_rate() -> None:
    trade = _trade()
    trade.update(entry_price=111, exit_price=101)  # Intent prices are not fills.
    peer = _trade(2, 2, start=2, end=110)
    payment = _payment(60, net=3, credited=0.6)
    payment["delta"]["fundingRate"] = "-0.002"
    assert reconcile(trade, [trade, peer], _fills(trade), [payment])["funding_usd"] == -0.2


def test_shared_statement_conserves_costs_across_many_entries_and_exits() -> None:
    # All six hours have an externally visible position, including two net shorts.
    trades = [(3, 5, 375), (-1, 20, 80), (-4, 95, 225), (2, 210, 320), (1, 250, 370)]
    book = [_trade(i, units, start, stop) for i, (units, start, stop) in enumerate(trades, 1)]
    fills = [f for row in book for f in _fills(row)]
    payments = [_payment(i * 60, q, -q * 0.05) for i, q in enumerate((2, -1, -1, 5, 6, 4), 1)]
    outcomes = [reconcile(row, book, fills, payments) for row in book]
    assert all(o["ok"] for o in outcomes)
    credits = sum(float(p["delta"]["usdc"]) for p in payments)
    assert sum(o["funding_usd"] for o in outcomes) == pytest.approx(-credits)
    gross = sum(10 * q for q, _, _ in trades)
    assert sum(o["net_usd"] for o in outcomes) == pytest.approx(gross - 0.06 * len(trades) + credits)


def test_orders_across_settlement_and_impossible_chronology() -> None:
    trade = _trade(start=59, end=61)
    first, last = _fills(trade)
    for offsets in [(0, 1), (-1, 1), (1000, -1000)]:
        assert not reconcile(trade, [trade], [{**first, "time": _time(60) + offsets[0]},
                                              {**last, "time": _time(60) + offsets[1]}], [_payment()])["ok"]
    another = {**first, "sz": "0.5", "tid": 1001, "time": _time(60) + 1}
    assert not reconcile(trade, [trade], [{**first, "sz": "0.5"}, another, last], [_payment()])["ok"]


@pytest.mark.parametrize("bad", [None, "", False, 1, [], {}, {"time": "bad"}])
def test_malformed_records_fail_closed(bad: object) -> None:
    trade = _trade()
    fills = _fills(trade)
    for args in ((bad, [trade], fills, [_payment()]), (trade, [bad], fills, [_payment()]),
                 (trade, [trade], [bad], [_payment()]), (trade, [trade], fills, [bad])):
        reply = reconcile(*args)
        assert reply["ok"] is False and reply["reason"]
        assert "net_usd" not in reply


@pytest.mark.parametrize("mode", ["disaster_stop", "kill_switch_flatten"])
@pytest.mark.parametrize("sizes", [(1, 3), (-3, -1), (3, -1), (1, -3)])
def test_flatten_allocates_one_real_exit_across_the_signed_book(mode: str, sizes: tuple[int, int]) -> None:
    book = [_trade(i, size) for i, size in enumerate(sizes, 1)]
    for row in book:
        row["signal_data"].update(netting_close_mode=mode, exit_exchange_order_id="51")
    total = sum(sizes)
    fills = [_fills(row)[0] for row in book]
    fills.append({**_fills(book[0])[1], "side": "A" if total > 0 else "B", "sz": str(abs(total)), "fee": "0.08"})
    payments = [_payment(60, total, -0.1 * total)]
    outcomes = [reconcile(row, book, fills, payments) for row in book]
    assert all(o["ok"] for o in outcomes)
    assert [o["fees_usd"] for o in outcomes] == pytest.approx([0.03 + 0.02 * abs(q) for q in sizes])
    assert [o["funding_usd"] for o in outcomes] == pytest.approx([q * 0.1 for q in sizes])
    assert sum(o["net_usd"] for o in outcomes) == pytest.approx(10 * total - 0.14 - 0.1 * total)


@pytest.mark.parametrize("mode", ["disaster_stop", "kill_switch_flatten"])
def test_flatten_single_slice_and_delayed_disaster_settlement(mode: str) -> None:
    trade = _trade(end=45)
    fills = _fills(trade)
    sd = trade["signal_data"]
    sd.update(netting_close_mode=mode)
    if mode == "disaster_stop":
        sd.update(netting_disaster_stop_oid="11", netting_exchange_filled_at=trade["closed_at"])
        trade["closed_at"] = (_BASE + timedelta(minutes=85)).isoformat()
    assert reconcile(trade, [trade], fills, [])["net_usd"] == pytest.approx(9.94)
    sd["netting_disaster_stop_oid"] = "45"
    assert not reconcile(trade, [trade], fills, [])["ok"]


@pytest.mark.parametrize("fault", ["missing_entry", "partial", "reused", "inconsistent", "unrelated", "account",
                                  "wrong_price", "unmatched", "zero_net", "estimated", "late_entry", "stop_time"])
def test_flatten_never_imputes_unknown_slices(fault: str) -> None:
    a, b = _trade(end=45), _trade(2, end=45)
    book = [a, b]
    for row in book:
        row["signal_data"].update(netting_close_mode="disaster_stop", exit_exchange_order_id="51")
    first, close = _fills(a)
    close["sz"] = "2"
    fills = [first, _fills(b)[0], close]
    sd = b["signal_data"]
    if fault == "missing_entry":
        fills.pop(1)
    elif fault == "partial":
        close["sz"] = "1"
    elif fault == "reused":
        sd["entry_exchange_order_id"] = "10"
    elif fault == "inconsistent":
        sd["netting_close_mode"] = "kill_switch_flatten"
    elif fault == "unrelated":
        sd["netting_close_mode"] = "reduce"
    elif fault == "account":
        sd.update(netting_account="B", netting_close_account="B")
    elif fault == "wrong_price":
        b["fill_exit_price"] = 999
    elif fault == "unmatched":
        book.append(_trade(3, end=None))
        fills.append(_fills(book[-1])[0])
    elif fault == "zero_net":
        b["direction"] = "SHORT"
        fills[1]["side"] = "A"
    elif fault == "estimated":
        sd["netting_fill_price_estimated"] = True
    elif fault == "late_entry":
        b["opened_at"] = (_BASE + timedelta(minutes=44)).isoformat()
        fills[1]["time"] = _time(45) + 20
    elif fault == "stop_time":
        for row in book:
            row["signal_data"]["netting_exchange_filled_at"] = (_BASE + timedelta(minutes=44)).isoformat()
    assert not reconcile(a, book, fills, [])["ok"]


def test_multi_ioc_kill_switch_needs_exact_order_set_and_aggregate_vwap() -> None:
    trade = _trade(end=45)
    first, close = _fills(trade)
    close.update(sz="0.25", px="107")
    retry = {**close, "oid": 12, "tid": 1200, "sz": "0.75", "px": "111", "fee": "0.06"}
    sd = trade["signal_data"]
    sd.update(netting_close_mode="kill_switch_flatten", exit_exchange_order_ids=["11", "12"])
    assert not reconcile(trade, [trade], [first, close, retry], [])["ok"]  # conflicting singular ID
    del sd["exit_exchange_order_id"]
    assert reconcile(trade, [trade], [first, close, retry], [])["net_usd"] == pytest.approx(9.88)
    assert not reconcile(trade, [trade], [first, {**close, "sz": "1", "px": "110"}], [])["ok"]
    for ids in (["11", "11"], ["11", "10"], ["11", "12", "13"]):
        sd["exit_exchange_order_ids"] = ids
        assert not reconcile(trade, [trade], [first, close, retry], [])["ok"]


def test_legacy_peer_requires_both_wallet_orders_and_exact_settlement_clock() -> None:
    trade = _trade(end=140)
    peer = _trade(2, -1, start=-120, end=60)
    peer["signal_data"].pop("netting_account")
    first, last = _fills(trade)
    hedge, release = _fills(peer)
    first.update(startPosition="-1")
    release.update(startPosition="0", time=_time(60) + 43000)
    last.update(startPosition="1")
    fills = [hedge, first, release, last]
    payments = [_payment(120)]
    clock = [{"time": _time(60) + 44, "coin": "ETH"}]
    book = [trade, peer]
    assert reconcile(trade, book, fills, payments)["reason"] == "need_funding_time"
    result = reconcile(trade, book, fills, payments, market=clock)
    assert result["ok"] and result["settlements"] == 1 and result["funding_usd"] == 0.1
    for bad in ([], clock * 2, [{"time": _time(60) + 44000, "coin": "ETH"}],
                [{"time": _time(60) + 44, "coin": "BTC"}]):
        assert not reconcile(trade, book, fills, payments, market=bad)["ok"]
    for partial in (fills[1:], [hedge, first, last], [{**hedge, "px": 101}, *fills[1:]]):
        assert not reconcile(trade, book, partial, payments, market=clock)["ok"]
    assert not reconcile(peer, book, fills, payments, market=clock)["ok"]
    assert "netting_account" not in peer["signal_data"]


def test_daily_funding_cannot_stand_in_for_an_hour() -> None:
    trade, payment = _trade(), _payment()
    payment["delta"]["nSamples"] = 24
    assert reconcile(trade, [trade], _fills(trade), [payment])["reason"] == "aggregated_funding"


@pytest.mark.parametrize("delayed", [False, True])
def test_carried_peer_proves_exposure_without_using_estimated_close(delayed: bool) -> None:
    trade = _trade(size=-3, start=12, end=140)
    peer = _trade(2, size=1, start=1, end=11 if delayed else 170)
    entry, release = _fills(peer)
    first, last = _fills(trade)
    first.update(startPosition="1")
    last.update(startPosition="-3" if delayed else "-2")
    release.update(time=_time(90), startPosition="-2", px="150", fee="1")
    peer["signal_data"].pop("exit_exchange_order_id")
    peer["signal_data"].update(netting_close_mode="carried", netting_under_minimum_close=True,
                               netting_fill_price_estimated=True)
    fills = [entry, first, last] + ([release] if delayed else [])
    payments = [_payment(60, -2, 0.2), _payment(120, -3 if delayed else -2, 0.3 if delayed else 0.2)]
    book = [trade, peer]
    original = deepcopy(book)
    result = reconcile(trade, book, fills, payments)
    assert result["ok"] and result["funding_usd"] == pytest.approx(-0.6)
    assert result["fees_usd"] == pytest.approx(0.06)
    assert book == original
    assert not reconcile(peer, book, fills, payments)["ok"]
    assert not reconcile(trade, book, fills[1:], payments)["ok"]
    if delayed:
        for additional in ([], [{**release, "sz": "0.5"}], [{**release, "side": "B"}],
                           [{**release, "startPosition": "0"}], [release, {**release, "oid": 40, "tid": 901}]):
            assert not reconcile(trade, book, fills[:-1] + additional, payments)["ok"]
    peer["signal_data"]["partial_close"] = True
    assert not reconcile(trade, book, fills, payments)["ok"]
