"""Public history capture and report-only attribution in an isolated profile."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from forven import db, probation_costs, receipt_sync
from forven.api_domains.trading import read_daily_pnl, read_daily_pnl_trades
from forven.portfolio.accounting import audit_closes
from forven.portfolio.maker_close import netting_account_tag
from forven.receipt_archive import NAME
from tests.test_probation_cost_verify_job import _add_netted_trade

WALLET = "0x" + "1" * 40
ACCOUNT = netting_account_tag(WALLET, False)
START = datetime(2026, 12, 3, 3, 5, tzinfo=timezone.utc)
SINCE = int(START.timestamp()) * 1000 - 120000


@pytest.fixture
def history(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict]]:
    db.kv_set("forven:settings", {"hyperliquid_wallet": WALLET, "hyperliquid_testnet": False})
    monkeypatch.setattr(probation_costs, "_account", lambda: (False, ACCOUNT))
    fills, funding = _add_netted_trade("S1", "report", hour_id=1, start=START, end=START + timedelta(minutes=70),
                                       entry_oid=10, exit_oid=12, account=ACCOUNT)
    raw = {"userFillsByTime": fills, "userFunding": funding}

    def fetch(wallet: str, testnet: bool, kind: str, start: int, end: int) -> list[dict]:
        assert wallet == WALLET and testnet is False
        return [r for r in raw[kind] if start <= r["time"] <= end]

    monkeypatch.setattr(receipt_sync, "_fetch", fetch)
    monkeypatch.setattr(receipt_sync, "time", type("Clock", (), {"time": lambda: START.timestamp() + 7200}))
    return raw


def _net() -> float | None:
    return read_daily_pnl(month="2026-12", execution_type="live")["summary"]["net_pnl"]


def test_reports_use_archive_without_altering_ledger_or_probation(forven_db: Path, history: dict) -> None:
    profile = forven_db.parent
    assert _net() is None
    with db.get_db() as conn:
        before = dict(conn.execute("SELECT * FROM trades").fetchone())
    result = receipt_sync.sync(profile, since=SINCE)
    assert result["closes"] == {"verified": 1}
    assert receipt_sync.sync(profile) == result
    assert _net() == 0.72
    detail = read_daily_pnl_trades("2026-12-03")["trades"][0]
    assert detail["net_pnl_usd"] == 0.72
    assert detail["fees_usd"] == 0.08 and detail["funding_usd"] == 0.2
    with db.get_db() as conn:
        row = dict(conn.execute("SELECT * FROM trades").fetchone())
        assert row == before
        probation_costs.attach(conn, "S1", [row])
        assert "verified_costs" not in row
        assert not probation_costs._stored(conn, "S1")
        coverage = audit_closes(conn, START, START + timedelta(hours=2))
        assert coverage["verified"] == 1 and coverage["verified_usd"] == "0.72"
    with closing(sqlite3.connect(profile / NAME)) as archive:
        assert archive.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 3
        receipt = json.loads(archive.execute("SELECT receipt FROM matches").fetchone()[0])
        assert receipt["costs"]["fees_usd"] == 0.08
        assert receipt["costs"]["funding_usd"] == 0.2
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET size=2")
        assert audit_closes(conn, START, START + timedelta(hours=2))["verified"] == 0
    assert _net() is None


def test_aggregate_never_becomes_payment_and_late_hour_survives(forven_db: Path, history: dict) -> None:
    profile = forven_db.parent
    payment = history["userFunding"][0]
    aggregate = {**payment, "delta": {**payment["delta"], "nSamples": 13}}
    history["userFunding"] = [aggregate]
    first = receipt_sync.sync(profile, since=SINCE)
    assert first["aggregates_held"] == 1 and first["hourly_funding"] == 0
    assert first["entry_fees"] == first["exit_fees"] == 1
    assert _net() is None
    detail = read_daily_pnl_trades("2026-12-03")["trades"][0]
    assert detail["fees_usd"] is None and detail["funding_usd"] is None
    history["userFunding"] = [payment]
    assert receipt_sync.sync(profile)["hourly_funding"] == 1
    history["userFunding"] = [aggregate]
    assert receipt_sync.sync(profile)["hourly_funding"] == 1
    assert _net() == 0.72


def test_legacy_entry_requires_both_wallet_orders_and_complete_costs(forven_db: Path, history: dict) -> None:
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_remove(signal_data, '$.netting_account')")
        original = dict(conn.execute("SELECT * FROM trades").fetchone())
    profile = forven_db.parent
    fills = history["userFillsByTime"]
    funding = history["userFunding"]
    history.update(userFillsByTime=fills[1:], userFunding=[])
    receipt_sync.sync(profile, since=SINCE)
    assert _net() is None
    history["userFillsByTime"] = fills
    receipt_sync.sync(profile)
    assert _net() is None
    history["userFunding"] = funding
    assert receipt_sync.sync(profile)["closes"] == {"verified": 1}
    assert _net() == 0.72
    with db.get_db() as conn:
        assert dict(conn.execute("SELECT * FROM trades").fetchone()) == original
        probation_costs.attach(conn, "S1", [original])
        assert "verified_costs" not in original
        conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.netting_close_account','other')")
    assert _net() is None
    receipt_sync.sync(profile)
    assert _net() is None


def test_legacy_exit_candidate_stays_advisory(forven_db: Path, history: dict) -> None:
    with db.get_db() as conn:
        conn.execute("""UPDATE trades SET signal_data=json_remove(signal_data, '$.netting_account',
                     '$.netting_close_account', '$.exit_exchange_order_id')""")
    result = receipt_sync.sync(forven_db.parent, since=SINCE)
    assert result["entry_fees"] == 1 and result["exit_fees"] == 0
    assert result["candidate_exits"] == 1 and _net() is None
    history["userFillsByTime"].append({**history["userFillsByTime"][1], "tid": 214, "oid": 14})
    assert receipt_sync.sync(forven_db.parent)["candidate_exits"] == 0
    assert _net() is None


def test_account_switch_or_corrupt_receipt_invalidates_reporting(forven_db: Path, history: dict) -> None:
    profile = forven_db.parent
    receipt_sync.sync(profile, since=SINCE)
    with closing(sqlite3.connect(profile / NAME)) as archive, archive:
        archive.execute("UPDATE matches SET receipt=json_set(receipt,'$.costs.net_usd',999)")
    assert _net() is None
    receipt_sync.sync(profile)
    assert _net() == 0.72
    db.kv_set("forven:settings", {"hyperliquid_wallet": WALLET, "hyperliquid_testnet": True})
    assert _net() is None
    with pytest.raises(ValueError, match="wallet or network"):
        receipt_sync.sync(profile)


def test_bad_batch_does_not_advance_or_replace_evidence(
    forven_db: Path, history: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = forven_db.parent
    receipt_sync.sync(profile, since=SINCE)
    with closing(sqlite3.connect(profile / NAME)) as archive:
        before = archive.execute("SELECT * FROM capture").fetchall()
        monkeypatch.setattr(receipt_sync, "time", type("Clock", (), {"time": lambda: START.timestamp() + 8000}))
        history["userFillsByTime"][0]["fee"] = "10"
        with pytest.raises(ValueError, match="Conflicting"):
            receipt_sync.sync(profile)
        history["userFillsByTime"].append(history["userFillsByTime"][0])
        with pytest.raises(ValueError, match="Duplicate"):
            receipt_sync.sync(profile)
        assert archive.execute("SELECT * FROM capture").fetchall() == before
        assert archive.execute("SELECT COUNT(*) FROM events").fetchone() == (3,)
    assert _net() == 0.72


def test_capture_recovers_after_failure_and_uses_overlapping_window(
    forven_db: Path, history: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = forven_db.parent
    receipt_sync.sync(profile, since=SINCE)
    now = START.timestamp() + 12 * 3600
    monkeypatch.setattr(receipt_sync, "time", type("Clock", (), {"time": lambda: now}))
    fetch = receipt_sync._fetch
    calls = []

    def fail(wallet: str, testnet: bool, kind: str, start: int, end: int) -> list[dict]:
        calls.append((kind, start, end))
        if kind == "userFunding":
            raise TimeoutError
        return fetch(wallet, testnet, kind, start, end)

    monkeypatch.setattr(receipt_sync, "_fetch", fail)
    with pytest.raises(TimeoutError):
        receipt_sync.sync(profile)
    assert len(calls) == 2 and calls[0][1] == SINCE
    monkeypatch.setattr(receipt_sync, "_fetch", fetch)
    receipt_sync.sync(profile)
    monkeypatch.setattr(receipt_sync, "_fetch", fail)
    with pytest.raises(TimeoutError):
        receipt_sync.sync(profile)
    assert calls[-1][1] == int(now * 1000) - 6 * 3_600_000
    assert _net() == 0.72


def test_capture_rechecks_wallet_before_advancing(
    forven_db: Path, history: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch = receipt_sync._fetch

    def changed(wallet: str, testnet: bool, kind: str, start: int, end: int) -> list[dict]:
        db.kv_set("forven:settings", {"hyperliquid_wallet": WALLET, "hyperliquid_testnet": True})
        return fetch(wallet, testnet, kind, start, end)

    monkeypatch.setattr(receipt_sync, "_fetch", changed)
    with pytest.raises(ValueError, match="changed during capture"):
        receipt_sync.sync(forven_db.parent, since=SINCE)
    with closing(sqlite3.connect(forven_db.parent / NAME)) as archive:
        assert not archive.execute("SELECT * FROM capture").fetchall()
        assert not archive.execute("SELECT * FROM events").fetchall()


def test_automatic_collection_initializes_and_shares_cursor(
    forven_db: Path, history: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from filelock import FileLock

    from forven.config import FORVEN_HOME

    assert FORVEN_HOME == forven_db.parent
    archive = FORVEN_HOME / NAME
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET execution_type='paper'")
    assert receipt_sync.sync_due() is None and not archive.exists()
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET execution_type='live'")
    with FileLock(str(archive) + ".lock"):
        assert receipt_sync.sync_due() is None and not archive.exists()
    assert receipt_sync.sync_due()["closes"] == {"verified": 1}
    assert _net() == 0.72
    with closing(sqlite3.connect(archive)) as conn:
        assert conn.execute("SELECT since_ms FROM capture").fetchone()[0] == SINCE // 86400000 * 86400000
    monkeypatch.setattr(receipt_sync, "_fetch", lambda *args: pytest.fail("duplicate fetch"))
    assert receipt_sync.sync_due() is None
    monkeypatch.setattr(receipt_sync, "time", type("Clock", (), {"time": lambda: START.timestamp() + 7801}))
    monkeypatch.setattr(receipt_sync, "_fetch", lambda *args: [])
    assert receipt_sync.sync_due()["closes"] == {"verified": 1}


def _old_close(history: dict, monkeypatch: pytest.MonkeyPatch) -> int:
    with db.get_db() as conn:
        conn.execute("""UPDATE trades SET signal_data=json_set(json_remove(signal_data,
            '$.netting_account', '$.netting_close_account', '$.netting_close_mode', '$.exit_exchange_order_id'),
            '$.close_price_source','fill_exit_price','$.close_incomplete',json('false'),'$.close_reason','signal',
            '$.entry_finalization_state','finalized_direct','$.entry_exchange_client_order_id','client')""")
        conn.execute("UPDATE trades SET closed_at=?", ((START + timedelta(minutes=130)).isoformat(),))
    entry, exit_fill = history["userFillsByTime"]
    entry.update(cloid="client", startPosition="0", closedPnl="0", dir="Open Long")
    exit_fill.update(startPosition="1", closedPnl="1", dir="Close Long", time=entry["time"] + 130 * 60000)
    day = SINCE // 86400000 * 86400000
    history["userFunding"][0]["time"] = day
    history["userFunding"][0]["delta"]["nSamples"] = 2
    monkeypatch.setattr(receipt_sync, "time", type("Clock", (), {"time": lambda: START.timestamp() + 86400}))
    return day


def test_complete_round_trip_uses_whole_posting_for_reports_only(
    forven_db: Path, history: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = _old_close(history, monkeypatch)
    with db.get_db() as conn:
        original = dict(conn.execute("SELECT * FROM trades").fetchone())
    assert receipt_sync.sync(forven_db.parent, since=day)["closes"] == {"verified_round_trip": 1}
    assert _net() == 0.72
    with db.get_db() as conn:
        assert dict(conn.execute("SELECT * FROM trades").fetchone()) == original
        probation_costs.attach(conn, "S1", [original])
        assert "verified_costs" not in original
        conn.execute("UPDATE trades SET size=2")
    assert _net() is None


@pytest.mark.parametrize("gap", ["other_fill", "samples", "position", "wrong_client", "pnl", "delay", "partial_day"])
def test_legacy_proof_rejects_ambiguous_round_trip(
    forven_db: Path, history: dict, monkeypatch: pytest.MonkeyPatch, gap: str,
) -> None:
    day = _old_close(history, monkeypatch)
    entry, exit_fill = history["userFillsByTime"]
    if gap == "other_fill":
        history["userFillsByTime"].append({**entry, "tid": 901, "oid": 903, "time": day + 5000})
    elif gap == "samples":
        history["userFunding"][0]["delta"]["nSamples"] = 3
    elif gap == "position":
        exit_fill["startPosition"] = "2"
    elif gap == "wrong_client":
        entry["cloid"] = "other"
    elif gap == "pnl":
        exit_fill["closedPnl"] = "0"
    elif gap == "delay":
        exit_fill["time"] -= 3000
    else:
        monkeypatch.setattr(receipt_sync, "time", type("Clock", (), {"time": lambda: START.timestamp() + 10800}))
    assert receipt_sync.sync(forven_db.parent, since=day)["candidate_exits"] == 1
    assert _net() is None


def test_intrahour_round_trip_uses_slice_price_without_wallet_pnl(
    forven_db: Path, history: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = _old_close(history, monkeypatch)
    entry, exit_fill = history["userFillsByTime"]
    entry["startPosition"] = "2"
    exit_fill.update(startPosition="3", time=entry["time"] + 120000, closedPnl="-0.5")
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET closed_at=?", ((START + timedelta(minutes=2)).isoformat(),))
    assert receipt_sync.sync(forven_db.parent, since=day)["closes"] == {"verified_round_trip": 1}
    assert _net() == 0.92


def test_manual_recovery_needs_wallet_continuity_and_hourly_funding(
    forven_db: Path, history: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_close(history, monkeypatch)
    with db.get_db() as conn:
        conn.execute("""UPDATE trades SET exit_price=fill_exit_price, fill_exit_price=NULL,
          signal_data=json_set(signal_data,'$.netting_account',?,'$.close_reason','manual_force_close',
          '$.close_price_source','manual_close')""", (ACCOUNT,))
    day = SINCE // 86400000 * 86400000
    assert receipt_sync.sync(forven_db.parent, since=day)["candidate_exits"] == 1
    assert _net() is None
    payment = history["userFunding"][0]
    history["userFunding"] = [
        {"time": day + i * 3600000 + 20, "delta": {**payment["delta"], "nSamples": 1}}
        for i in (4, 5)
    ]
    assert receipt_sync.sync(forven_db.parent, since=day)["closes"] == {"verified_round_trip": 1}
    assert _net() == 0.52
    with db.get_db() as conn:
        assert conn.execute("SELECT fill_exit_price FROM trades").fetchone()[0] is None
    history["userFillsByTime"].append({**history["userFillsByTime"][0], "oid": 31, "tid": 415,
                                       "time": day + 4 * 3600000})
    assert receipt_sync.sync(forven_db.parent, since=day)["candidate_exits"] == 1
    assert _net() is None


@pytest.mark.parametrize("gap", ["", "client", "position", "price"])
def test_truncated_split_entry_needs_full_client_bound_execution(
    forven_db: Path, history: dict, gap: str,
) -> None:
    with db.get_db() as conn:
        conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,
           '$.entry_exchange_client_order_id','client','$.entry_finalization_state','finalized_direct')""")
    first = history["userFillsByTime"][0]
    first.update(cloid="client", sz="0.3", startPosition="0")
    last = {**first, "sz": "0.7", "px": "100.01", "tid": 555, "startPosition": "0.3"}
    if gap == "client":
        last["cloid"] = "other"
    elif gap == "position":
        last["startPosition"] = "2"
    elif gap == "price":
        last["px"] = "100.02"
    history["userFillsByTime"].append(last)
    receipt_sync.sync(forven_db.parent, since=SINCE)
    if gap:
        assert _net() is None
    else:
        assert _net() == pytest.approx(0.673, abs=0.005)
        with db.get_db() as conn:
            assert conn.execute("SELECT fill_entry_price FROM trades").fetchone()[0] == 100
            conn.execute("UPDATE trades SET signal_data=json_remove(signal_data,'$.entry_exchange_client_order_id')")
        assert _net() is None


def test_desk_estimates_isolated_and_invalidated(
    forven_db: Path, history: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.api_domains.trading_journal import build_fills

    day = _old_close(history, monkeypatch)
    entry, exit_fill = history["userFillsByTime"]
    # Two separate round trips share one funding posting. The exact split is unknown.
    history["userFillsByTime"] += [
        {**entry, "oid": 20, "tid": 220, "time": entry["time"] + 4 * 3600000, "cloid": "other"},
        {**exit_fill, "oid": 22, "tid": 222, "time": exit_fill["time"] + 4 * 3600000},
    ]
    history["userFunding"][0]["delta"]["nSamples"] = 4
    with db.get_db() as conn:
        original = dict(conn.execute("SELECT * FROM trades").fetchone())
    receipt_sync.sync(forven_db.parent, since=day)
    row = build_fills("live")["fills"][0]
    estimate = row["reconstruction"]
    assert estimate["method"] == "candidate" and estimate["daily_allocation"]
    assert estimate["estimated_pnl_usd"] == 0.82 and estimate["funding_credit_usd"] == -0.1
    assert row["net_pnl_usd"] is None and row["costs_usd"] is None and _net() is None
    assert row["measurement_status"] == "unavailable"
    with db.get_db() as conn:
        assert dict(conn.execute("SELECT * FROM trades").fetchone()) == original
        probation_costs.attach(conn, "S1", [original])
        assert "verified_costs" not in original
    with closing(sqlite3.connect(forven_db.parent / NAME)) as archive, archive:
        archive.execute("UPDATE desk_estimates SET payload='{}'")
    assert "reconstruction" not in build_fills("live")["fills"][0]
    receipt_sync.sync(forven_db.parent, since=day)
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET size=2")
    assert "reconstruction" not in build_fills("live")["fills"][0]
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET size=1")
    db.kv_set("forven:settings", {"hyperliquid_wallet": WALLET, "hyperliquid_testnet": True})
    assert "reconstruction" not in build_fills("live")["fills"][0]


def test_desk_no_estimate_for_missing_funding_or_ambiguous_orders(
    forven_db: Path, history: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.api_domains.trading_journal import build_fills

    day = _old_close(history, monkeypatch)
    entry, exit_fill = history["userFillsByTime"]
    exit_fill.update(time=exit_fill["time"] + 900000, cloid="maintenance")
    history["userFunding"][0]["delta"]["nSamples"] = 3
    receipt_sync.sync(forven_db.parent, since=day)
    assert "reconstruction" not in build_fills("live")["fills"][0]


@pytest.mark.parametrize("kind", ["shared", "delayed", "duplicate", "reserved", "quantity", "late"])
def test_estimate_exit_ownership(kind: str) -> None:
    from decimal import Decimal

    from forven.receipt_estimates import _Fill, _assign

    def fill(oid: str, at: int, amount: int, before: int) -> _Fill:
        return _Fill(oid, at, Decimal(amount), Decimal(100), Decimal("0.1"), Decimal(before), "client")

    entries = {"a": fill("1", 1, -1, 0), "b": fill("2", 2, -2, -1)}
    exits = [fill("3", 4000, 3 if kind == "shared" else 1, -3)]
    if kind == "duplicate":
        exits.append(fill("4", 5000, 1, -2))
    if kind == "quantity":
        exits = [fill("3", 4000, 4, -4)]
    if kind == "late":
        exits = [fill("3", 90000000, 1, -3)]
    result = _assign(exits, entries, {"a": 3000, "b": 3100}, {},
                     {"3"} if kind == "reserved" else set(), {"b"} if kind in ("shared", "quantity") else set())
    if kind == "shared":
        assert result == {"a": (exits[0], "shared"), "b": (exits[0], "shared")}
    elif kind == "delayed":
        assert result == {"a": (exits[0], "delayed")}
    else:
        assert not result


def test_desk_shared_exit_conserves_fees_and_funding() -> None:
    from decimal import Decimal

    from forven.receipt_estimates import _Fill, _asset

    day = SINCE // 86400000 * 86400000
    h = 3600000
    book, matches, tape = [], {}, []
    for tid, size, before in (("1", 1, 0), ("2", 2, 1)):
        meta = dict(netting=True, close_reason="kill_switch", close_incomplete=False,
                    entry_exchange_order_id=tid, entry_exchange_client_order_id=tid,
                    entry_finalization_state="finalized_direct")
        closed_at = datetime.fromtimestamp((day + 3 * h + 95000) / 1000, timezone.utc)
        book.append({"id": tid, "size": size, "closed_at": closed_at.isoformat(), "signal_data": meta})
        matches[tid] = (ACCOUNT, tid, "missing_account", "0.01", None, None, None)
        tape.append(_Fill(tid, day + h + int(tid) * 90000, Decimal(size), Decimal(10),
                          Decimal("0.01"), Decimal(before), tid))
    tape.append(_Fill("3", day + 3 * h + 90000, Decimal(-3), Decimal(11), Decimal("0.06"), Decimal(3), None))
    funding = [{"time": day, "delta": {"nSamples": 2, "szi": "3", "usdc": "-0.3"}}]
    values = _asset(book, tape, matches, ACCOUNT, funding, day, day + 24 * h)
    assert values["1"]["method"] == values["2"]["method"] == "shared"
    assert sum(x["fees_usd"] for x in values.values()) == pytest.approx(0.08)
    assert sum(x["funding_credit_usd"] for x in values.values()) == pytest.approx(-0.3)
    assert sum(x["estimated_pnl_usd"] for x in values.values()) == pytest.approx(2.62)
