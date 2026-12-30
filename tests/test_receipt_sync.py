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
