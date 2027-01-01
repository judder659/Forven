"""Snapshot-only mainnet research. Construct all fills and receipts locally."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from typing import NoReturn

import pytest

from forven import probation_costs as costs, receipt_archive
from forven.portfolio.maker_close import netting_account_tag
from forven.research_missions import mainnet_evidence as evidence
from forven.research_missions.mainnet import Report
from forven.work_budget import WorkDeadlineExceeded, work_budget
from tests.mission_paper_helpers import A, B, seed_book

NOW = "2026-11-01T13:05:06+00:00"
START = "2026-10-25T00:00:00.000000+00:00"
END = "2026-11-01T00:00:00.000000+00:00"
WALLET = "0x" + "ac" * 20
TAG = netting_account_tag(WALLET, False)


@pytest.fixture
def ledger(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sqlite3.Connection]:
    def unexpected(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Research used a credential, network or sidecar path")

    monkeypatch.setattr(costs, "_account", unexpected)
    monkeypatch.setattr(costs, "account_reader", unexpected)
    monkeypatch.setattr(receipt_archive, "report_receipts", unexpected)
    with closing(sqlite3.connect(forven_db)) as conn:
        conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES('forven:settings',?)", (
            json.dumps({"hyperliquid_wallet": WALLET, "hyperliquid_testnet": False}),
        ))
        yield conn


def _read(conn: sqlite3.Connection) -> dict:
    conn.commit()
    conn.execute("PRAGMA query_only=ON")
    conn.execute("BEGIN")
    before = conn.total_changes
    try:
        result = evidence.measure(conn, NOW)
        assert Report.model_validate(result).model_dump() == result
        assert conn.in_transaction and before == conn.total_changes
    finally:
        conn.rollback()
        conn.execute("PRAGMA query_only=OFF")
    assert set(result) == {"start", "end", "live_verified", "live_unverified", "paper_members", "findings"}
    assert result["start"] == START and result["end"] == END
    assert len(result["findings"]) <= 10
    for item in result["findings"]:
        assert set(item) == {"key", "title", "evidence", "action", "repeated"}
        assert max(len(item[k]) for k in ("key", "title", "action")) <= 180 and len(item["evidence"]) <= 240
    assert all(s not in json.dumps(result) for s in (WALLET, TAG, "private-"))
    return result


def _close(conn: sqlite3.Connection, tid: str, *, closed: str = START, **metadata: object) -> None:
    info = {
        "netting": True, "netting_account": TAG, "netting_close_account": TAG,
        "entry_exchange_order_id": "100", "exit_exchange_order_id": "101",
        "notes": "private-notes", **metadata,
    }
    conn.execute(
        """INSERT INTO trades(id,strategy_id,strategy,asset,direction,size,status,execution_type,
                               signal_data,opened_at,closed_at,pnl_usd)
           VALUES(?, 'S900', 'private-strategy', 'DOGE', 'short', 2, 'CLOSED', 'live', ?,
                  '2026-10-23T23:00:00Z', ?, 99)""",
        (tid, json.dumps(info), closed),
    )


def _receipt(conn: sqlite3.Connection, tid: str) -> None:
    book = costs._CostBook(costs._book(conn, "DOGE"))
    source = costs._cost_source(book.by_id[tid], book, TAG)
    assert source
    amounts = {"ok": True, "fees_usd": 0.01, "funding_usd": 0.02, "net_usd": -1}
    receipt = {"source": source, "costs": amounts, "checksum": costs._digest([source, amounts])}
    conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)",
                 (costs._KEY + "S900", json.dumps({tid: receipt})))


def test_receipts_require_bound_full_peer_book(ledger: sqlite3.Connection) -> None:
    _close(ledger, "private-live")
    _close(ledger, "private-estimate", netting_fill_price_estimated=True)
    _close(ledger, "private-missing")
    _close(ledger, "private-before", closed="2026-10-25T01:59:59.999999+02:00")
    _close(ledger, "private-end", closed="2026-10-31T20:00:00-04:00")
    _close(ledger, "private-test", forced_test_signal=True)
    _receipt(ledger, "private-live")
    report = _read(ledger)
    assert (report["live_verified"], report["live_unverified"]) == (1, 2)
    assert report["findings"][0]["key"] == "live:receipts"
    # A prior-week overlapping trade can affect the funding allocation.
    ledger.execute("UPDATE trades SET size=3 WHERE id='private-before'")
    revised = _read(ledger)
    assert (revised["live_verified"], revised["live_unverified"]) == (0, 3)


@pytest.mark.parametrize("metadata", [
    {"pending_close_reconcile": True}, {"netting_fill_price_estimated": True}, {"funding_complete": False},
    {"emergency_ledger_adjustment": True}, {"funding_usd": "private-invalid"},
])
def test_unresolved_never_verified_even_with_receipt(ledger: sqlite3.Connection, metadata: dict) -> None:
    _close(ledger, "private-pending", **metadata)
    _receipt(ledger, "private-pending")
    report = _read(ledger)
    assert (report["live_verified"], report["live_unverified"]) == (0, 1)


def test_other_wallet_network_or_missing_identity_excluded(ledger: sqlite3.Connection) -> None:
    other = netting_account_tag(WALLET, True)
    _close(ledger, "private-testnet", netting_account=other, netting_close_account=other)
    _close(ledger, "private-conflict", testnet=True)
    _close(ledger, "private-legacy", netting_account=None)
    _receipt(ledger, "private-conflict")
    report = _read(ledger)
    assert (report["live_verified"], report["live_unverified"]) == (0, 0)
    assert report["findings"][0]["key"] == "live:identity"
    for value in (True, "false", None):
        ledger.execute("UPDATE kv SET value=? WHERE key='forven:settings'", (
            json.dumps({"hyperliquid_wallet": WALLET, "hyperliquid_testnet": value}),
        ))
        report = _read(ledger)
        assert report["live_verified"] is report["live_unverified"] is None
        assert report["findings"][0]["key"] == "live:unavailable"


def test_comparable_paper_only_and_no_raw_ledger_data(ledger: sqlite3.Connection) -> None:
    seed_book(ledger, END)
    report = _read(ledger)
    assert report["paper_members"] == 3
    issue, = [item for item in report["findings"] if item["repeated"]]
    assert issue["key"] == f"paper:overlap:{A}:{B}"
    assert issue["evidence"].count("14 matched half-days") == 2
    ledger.execute("INSERT INTO strategy_events(strategy_id,created_at,from_state,to_state) "
                   "VALUES(?,?,'paper','archived')", (A, END))
    assert not any(f["repeated"] for f in _read(ledger)["findings"])


def test_no_repeat_from_a_single_week(ledger: sqlite3.Connection) -> None:
    seed_book(ledger, END, windows=1)
    report = _read(ledger)
    assert not any(f["repeated"] for f in report["findings"])
    assert [f["key"] for f in report["findings"]] == ["live:empty", "paper:coverage"]


def test_current_incident_goes_to_risk_review(ledger: sqlite3.Connection) -> None:
    seed_book(ledger, END)
    ledger.execute("UPDATE scanner_signal_results SET block_reason='risk_halt' WHERE strategy_id=?", (B,))
    report = _read(ledger)
    assert not any(f["repeated"] for f in report["findings"])
    assert [f["key"] for f in report["findings"]] == ["live:empty", "paper:risk"]


def test_missing_paper_tables_and_stale_receipts(ledger: sqlite3.Connection) -> None:
    ledger.execute("DROP TABLE strategy_events")
    _close(ledger, "private-live")
    ledger.execute("UPDATE trades SET execution_type='LIVE',status='closed'")
    _receipt(ledger, "private-live")
    report = _read(ledger)
    assert report["paper_members"] is None
    assert [f["key"] for f in report["findings"]] == ["paper:unavailable"]
    assert (report["live_verified"], report["live_unverified"]) == (1, 0)
    ledger.execute("UPDATE kv SET value=json_set(value,'$.private-live.costs.net_usd',999) WHERE key=?",
                   (costs._KEY + "S900",))
    report = _read(ledger)
    assert (report["live_verified"], report["live_unverified"]) == (0, 1)
    ledger.execute("UPDATE trades SET closed_at='private-invalid'")
    report = _read(ledger)
    assert report["live_verified"] is report["live_unverified"] is None


@pytest.mark.parametrize("bound", ["_MAX_LEDGER", "_MAX_LIVE", "_MAX_BYTES", "_MAX_RECEIPT_BYTES", "_MAX_CLOSES"])
def test_bounds_never_publish_partial_receipts(
    ledger: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, bound: str,
) -> None:
    _close(ledger, "private-live")
    _receipt(ledger, "private-live")
    monkeypatch.setattr(evidence, bound, 0)
    report = _read(ledger)
    assert report["live_verified"] is report["live_unverified"] is None
    with pytest.raises(ValueError, match="snapshot"):
        evidence.measure(ledger, NOW)
    with work_budget(0), pytest.raises(WorkDeadlineExceeded):
        _read(ledger)


@pytest.mark.parametrize("ids", [[f"S{i}" for i in range(65)], ["S1", "invalid id"]])
def test_incomplete_cohort_is_unknown(ledger: sqlite3.Connection, ids: list[str]) -> None:
    ledger.executemany(
        "INSERT INTO strategy_events(strategy_id,created_at,from_state,to_state) VALUES(?,?,'gauntlet','paper')",
        [(sid, START) for sid in ids],
    )
    report = _read(ledger)
    assert report["paper_members"] is None
    assert report["findings"][-1]["key"] == "paper:coverage"
    assert "invalid id" not in json.dumps(report)


def test_paper_deadline_keeps_verified_receipts(ledger: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    _close(ledger, "known")
    _receipt(ledger, "known")

    def slow(*_: object) -> None:
        raise WorkDeadlineExceeded()

    monkeypatch.setattr(evidence, "_paper", slow)
    report = _read(ledger)
    assert report["live_verified"] == 1 and report["paper_members"] is None
    assert report["findings"][0]["key"] == "paper:unavailable"
    assert "time limit" in report["findings"][0]["evidence"]
