"""Follow BTC decisions from scanner persistence through the read-only paper projection."""

from contextlib import nullcontext
from datetime import datetime, timedelta
import json
import sqlite3

import pytest

from forven import scanner
from forven.execution_observations import record_execution_outcome
from forven.regime import RegimeState
from forven.research_missions.paper_observation import observe
from tests.mission_paper_helpers import A
from tests.test_mission_paper_observation import END, db as db
from tests.test_research_range_gap import KEY, seed_range_gap

QUIET = "2026-12-23T06:00:00+00:00"
ENTRY = "2026-12-23T01:00:00+00:00"
KERNEL = {"execution_decision": "kernel_managed"}


def _evaluate(
    conn: sqlite3.Connection, patch: pytest.MonkeyPatch, ts: str, *, entry: bool = False, detector: bool = True,
) -> dict:
    strategy = {"stage": "paper", "timeframe": "1h", "asset": "BTC"}
    signal = {"price": 100., "price_source": "candle_close", "entry_signal": entry,
              "btc_scan_regime": "VOLATILE", "btc_scan_confidence": 1.}
    item = {"strategy_id": A, "strategy": strategy, "signal": signal,
            "source_bar_open": (datetime.fromisoformat(ts) - timedelta(hours=1)).isoformat(), "source_close": 100.}
    patch.setattr("forven.db.get_db_best_effort", lambda **kw: nullcontext(conn))
    patch.setattr(scanner, "_scan_asset_group", lambda *args: [item])
    regime = RegimeState("RANGE_BOUND" if ts == QUIET else "TREND_UP", .8, 15., "mixed", 1., 50., "BTC")
    _, rows = scanner._evaluate_signal_matrix(
        {A: strategy}, {}, {}, {"BTC": regime} if detector else {},
        relaxed_trade_filters=True, use_live_price_for_signal_price=False,
    )
    key = rows[0]["evaluation_result_id"]
    assert key
    conn.execute("UPDATE scanner_signal_results SET ts=? WHERE id=?", (ts, key))
    return rows[0]


def _metrics(conn: sqlite3.Connection, key: int) -> dict:
    return json.loads(conn.execute("SELECT metrics_json FROM scanner_signal_results WHERE id=?", (key,)).fetchone()[0])


@pytest.mark.parametrize("case", [
    "complete", "signal_only", "missing_ledger", "hold", "halt", "failed", "expired", "skipped",
    "missing_detector", "missing_close", "different_close", "unconfirmed", "write_lost",
])
def test_only_completed_quiet_btc_evaluations_are_usable(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    seed_range_gap(db)
    db.execute("DELETE FROM scanner_signal_results WHERE strategy_id=? AND ts=?", (A, QUIET))
    item = _evaluate(db, monkeypatch, QUIET, detector=case != "missing_detector")
    key = item["evaluation_result_id"]
    preliminary = _metrics(db, key)
    if case == "missing_detector":
        assert "btc_scan_regime" not in preliminary
    else:
        assert preliminary["outcome"] == "pending" and preliminary["btc_scan_regime"] == "RANGE_BOUND"
    assert KEY not in observe(db, END)["assessed_keys"]
    diagnostic = {**KERNEL, "paper_evaluated_close_ts": datetime.fromisoformat(QUIET).timestamp()}
    if case == "hold":
        diagnostic["execution_decision"] = "manage_existing_only"
    if case == "halt":
        diagnostic["blocked_reason"] = "kill_switch"
    if case == "failed":
        diagnostic["execution_decision"] = "failed"
    if case == "expired":
        diagnostic["expired_paper_entries"] = 1
    if case == "missing_close":
        diagnostic.pop("paper_evaluated_close_ts")
    if case == "different_close":
        diagnostic["paper_evaluated_close_ts"] -= 3600
    if case == "write_lost":
        db.execute("PRAGMA query_only=ON")
    if case != "signal_only":
        record_execution_outcome(item, None if case == "missing_ledger" else {}, {}, diagnostic,
                                 ["SKIPPED"] if case == "skipped" else [])
    if case == "unconfirmed":
        db.execute("UPDATE scanner_signal_results SET metrics_json=json_remove(metrics_json,'$.outcome') WHERE id=?", (key,))
    result = observe(db, END)
    if case == "complete":
        assert _metrics(db, key)["outcome"] == "no_action"
        assert KEY in result["assessed_keys"] and result["metrics"]["btc_range"]["opportunities"] == 14
    else:
        assert KEY not in result["assessed_keys"]
    assert not result["limitations"]


@pytest.mark.parametrize("case", [
    "fallback", "missing_receipt", "wrong_receipt", "wrong_label", "blocked", "duplicate", "different_trade",
    "no_trade", "busy_quiet", "earlier_trade", "conflicting_duplicate",
])
def test_replacement_and_duplicate_require_the_exact_recorded_trade(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    seed_range_gap(db)
    db.execute("DELETE FROM scanner_signal_results WHERE strategy_id=? AND ts=?", (A, ENTRY))
    tid, = db.execute("SELECT id FROM trades WHERE strategy_id=? AND opened_at=?", (A, ENTRY)).fetchone()
    after = {tid: {"status": "OPEN", "fill_entry_price": 100.}}
    fallback = case in ("fallback", "missing_receipt", "wrong_receipt", "wrong_label", "blocked")
    item = _evaluate(db, monkeypatch, ENTRY, entry=not fallback)
    result = record_execution_outcome(item, {}, after, KERNEL, ["BLOCKED"] if case == "blocked" else [])
    assert result["outcome"] == "executed"
    if fallback:
        key = _metrics(db, item["evaluation_result_id"])["btc_fallback_id"]
        db.execute("UPDATE scanner_signal_results SET ts=? WHERE id=?", (ENTRY, key))
        receipt = _metrics(db, key)
        assert receipt["btc_scan_regime"] == "TREND_UP" and receipt["trade_ids"] == [tid]
        if case == "missing_receipt":
            db.execute("DELETE FROM scanner_signal_results WHERE id=?", (key,))
        if case == "wrong_receipt":
            db.execute("UPDATE scanner_signal_results SET metrics_json=json_set(metrics_json,'$.trade_ids[0]','other') WHERE id=?", (key,))
        if case == "wrong_label":
            db.execute("UPDATE scanner_signal_results SET metrics_json=json_set(metrics_json,'$.btc_scan_regime','RANGE_BOUND') WHERE id=?", (key,))
    else:
        stamp = ENTRY if case != "earlier_trade" else "2026-12-23T02:00:00+00:00"
        duplicate = _evaluate(db, monkeypatch, stamp, entry=case != "busy_quiet")
        if case == "different_trade":
            after = {"other": after[tid]}
        if case == "no_trade":
            after = {}
        if case == "conflicting_duplicate":
            db.execute("UPDATE scanner_signal_results SET metrics_json=json_set(metrics_json,'$.regime','range') WHERE id=?",
                       (duplicate["evaluation_result_id"],))
        record_execution_outcome(duplicate, after, after, KERNEL, [])
    observed = observe(db, END)
    if case in ("fallback", "duplicate", "busy_quiet"):
        assert KEY in observed["assessed_keys"]
        assert observed["metrics"]["regimes"]["opportunities"]["TREND_UP"] == 28
        assert observed["metrics"]["btc_range"]["opportunities"] == 14
    else:
        assert KEY not in observed["assessed_keys"]
