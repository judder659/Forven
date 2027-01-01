"""A paper coverage gap requires observed market conditions and verified entry history."""

from __future__ import annotations

import sqlite3

import pytest

from forven import db, scanner
from forven.regime import RegimeState
from forven.research_missions import paper_observation, portfolio, research_pilot as pilot
from tests.mission_paper_helpers import A, B, change_fills
from tests.test_research_delegated_paper import (
    _change, _cycle, at, book as book, enabled as enabled, isolated as isolated, profile as profile,
)

KEY = "gap:BTC:RANGE_BOUND"


def seed_range_gap(conn: sqlite3.Connection) -> None:
    """Extend the six-week book fixture with two flat BTC range evaluations each day."""
    change_fills(conn, B, direction="short")
    conn.execute("""
        UPDATE scanner_signal_results SET metrics_json=json_set(metrics_json,
            '$.btc_scan_regime', CASE WHEN strftime('%H',ts) IN ('06','18') THEN 'RANGE_BOUND' ELSE 'TREND_UP' END,
            '$.btc_scan_confidence', 0.8,
            '$.outcome', CASE WHEN executed=1 THEN 'executed' ELSE 'no_action' END,
            '$.btc_scan_close', CAST(strftime('%s',ts) AS INTEGER))
        WHERE symbol='BTC'
    """)


@pytest.fixture
def range_book(book: list[int]) -> list[int]:
    with db.get_db_immediate() as conn:
        seed_range_gap(conn)
    return book


def test_gap_requires_two_weeks_and_a_separate_follow_up(range_book: list[int]) -> None:
    with db.get_db() as conn:
        observation = paper_observation.observe(conn, at(0))
    metric = observation["metrics"]["btc_range"]
    assert (metric["opportunities"], metric["days"], metric["entries"]) == (14, 7, 0)
    assert len(set(metric["closes"])) == 14 and metric["version"] == "btc-range-v1"
    assert [i["key"] for i in observation["issues"]] == [KEY]
    _change()
    key = _cycle()
    assert key and _cycle() is None
    proposal, = portfolio.list_proposals()["items"]
    assert proposal["issue"]["key"] == KEY and proposal["issue"]["previous_evidence"]
    range_book[0] = 7
    assert _cycle() is None and pilot.detail(key)["state"] == "dispatched"
    range_book[0] = 8
    assert _cycle() is None
    result = pilot.detail(key)
    assert result["outcome"] == "persisted" and not result.get("alternatives")
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 0


@pytest.mark.parametrize("outcome", ["not_repeated", "unresolved"])
def test_verified_entry_falsifies_gap_but_missing_classification_cannot(
    range_book: list[int], outcome: str,
) -> None:
    _change()
    decision = _cycle()
    assert decision
    with db.get_db_immediate() as conn:
        if outcome == "not_repeated":
            conn.execute("""UPDATE scanner_signal_results SET metrics_json=json_set(metrics_json,
                         '$.regime','range', '$.btc_scan_regime','RANGE_BOUND')
                         WHERE symbol='BTC' AND ts LIKE '2026-11-02T01:%'""")
            conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,'$.kernel_regime','RANGE_BOUND')
                         WHERE asset='BTC' AND opened_at LIKE '2026-11-02T01:%'""")
        else:
            conn.execute("""UPDATE scanner_signal_results SET metrics_json=json_remove(metrics_json,'$.btc_scan_regime')
                         WHERE strategy_id=? AND ts LIKE '2026-11-02T06:%'""", (A,))
    range_book[0] = 8
    assert _cycle() is None
    assert pilot.detail(decision)["outcome"] == outcome


@pytest.mark.parametrize("case", [
    "nine_bars", "four_days", "risk", "kill_switch", "outage", "unknown", "zero_confidence",
    "missing", "conflict", "stale", "wrong_environment", "unclassified_entry", "busy", "failed",
])
def test_incomplete_or_ineligible_evidence_cannot_establish_gap(range_book: list[int], case: str) -> None:
    with db.get_db_immediate() as conn:
        if case in ("nine_bars", "four_days", "busy"):
            # Keep nine closes across seven days, or twelve across only four.
            selector = {
                "nine_bars": "(strftime('%H',ts)='06' OR (ts<? AND strftime('%H',ts)='18'))",
                "four_days": "(ts<? AND strftime('%H',ts) IN ('05','06','18'))",
                "busy": "(ts<? AND strftime('%H',ts) IN ('02','03'))",
            }[case]
            conn.execute(f"""
                UPDATE scanner_signal_results SET metrics_json=json_set(metrics_json, '$.btc_scan_regime',
                    CASE WHEN {selector} THEN 'RANGE_BOUND' ELSE 'TREND_UP' END)
                WHERE symbol='BTC' AND ts>=? AND ts<?
            """, (at({"nine_bars": -5, "four_days": -3, "busy": 0}[case]), at(-7), at(0)))
        elif case == "outage":
            conn.execute("DELETE FROM scanner_signal_results WHERE strategy_id=? AND ts LIKE '2026-10-31T06:%'", (A,))
        elif case == "unclassified_entry":
            conn.execute("""UPDATE scanner_signal_results SET metrics_json=json_remove(metrics_json,'$.regime')
                            WHERE strategy_id=? AND ts LIKE '2026-10-31T01:%'""", (A,))
        else:
            if case in ("risk", "kill_switch", "stale", "failed"):
                # Add a second print for the same bar so mark coverage alone cannot mask the hold.
                conn.execute("""INSERT INTO scanner_signal_results(strategy_id,ts,symbol,signal_type,matched,
                              executed,price,block_reason,metrics_json)
                              SELECT strategy_id,ts,symbol,signal_type,matched,executed,price,block_reason,metrics_json
                              FROM scanner_signal_results WHERE strategy_id=? AND ts LIKE '2026-10-31T06:%'""", (A,))
            update = {
                "risk": "block_reason='risk_limit'", "kill_switch": "block_reason='kill_switch'",
                "unknown": "metrics_json=json_set(metrics_json,'$.btc_scan_regime','unknown')",
                "zero_confidence": "metrics_json=json_set(metrics_json,'$.btc_scan_confidence',0)",
                "missing": "metrics_json=json_remove(metrics_json,'$.btc_scan_regime')",
                "conflict": "metrics_json=json_set(metrics_json,'$.btc_scan_regime','volatile')",
                "stale": "metrics_json=json_set(metrics_json,'$.bar_time','2026-10-15T00:00:00Z')",
                "wrong_environment": "metrics_json=json_set(metrics_json,'$.environment','paper_challenger')",
                "failed": "metrics_json=json_set(metrics_json,'$.outcome','failed')",
            }[case]
            conn.execute(f"""UPDATE scanner_signal_results SET {update}
                          WHERE id=(SELECT max(id) FROM scanner_signal_results
                          WHERE strategy_id=? AND ts LIKE '2026-10-31T06:%')""", (A,))
        observation = paper_observation.observe(conn, at(0))
    assert KEY not in observation["assessed_keys"]
    assert "btc_range" not in observation["metrics"]


def test_threshold_and_prior_week_both_required(range_book: list[int]) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("""UPDATE scanner_signal_results SET metrics_json=json_set(metrics_json,
                     '$.btc_scan_regime','TREND_UP') WHERE symbol='BTC' AND ts>=? AND ts<?""", (at(-2), at(0)))
        current = paper_observation.observe(conn, at(0))
        metric = current["metrics"]["btc_range"]
        assert metric["opportunities"] == 10 and metric["days"] == 5
        conn.execute("""UPDATE scanner_signal_results SET metrics_json=json_remove(metrics_json,'$.btc_scan_regime')
                     WHERE symbol='BTC' AND ts<?""", (at(-7),))
    _change()
    assert _cycle() is None


@pytest.mark.parametrize(("stage", "confidence", "valid"), [
    ("paper", 0.8, True), ("paper", 0, False), ("paper", float("nan"), False), ("live_graduated", 0.8, False),
])
def test_regime_telemetry_never_changes_signals(
    monkeypatch: pytest.MonkeyPatch, stage: str, confidence: float, valid: bool,
) -> None:
    strategy = {"stage": stage, "asset": "BTC", "timeframe": "1h"}
    signal = {"price": 100, "price_source": "candle_close", "regime": "trend_down"}
    item = {"strategy_id": A, "strategy": strategy, "signal": dict(signal),
            "source_bar_open": at(-1), "source_close": 100}
    state = RegimeState("RANGE_BOUND", confidence, 15.0, "mixed", 1.0, 50.0, "BTC")
    records = []
    monkeypatch.setattr(scanner, "_scan_asset_group", lambda *args: [item])
    monkeypatch.setattr(db, "record_signal_results", lambda rows: records.extend(rows) or [17])
    actual, outcomes = scanner._evaluate_signal_matrix(
        {A: strategy}, {}, {}, {"BTC": state}, relaxed_trade_filters=True, use_live_price_for_signal_price=False,
    )
    assert actual == {A: signal} and outcomes[0]["signal"] == signal
    record, = records
    assert record["signal_type"] == "evaluate" and not record["matched"] and record["block_reason"] == "no_signal"
    assert record["metrics"].get("btc_scan_regime") == ("RANGE_BOUND" if valid else None)
