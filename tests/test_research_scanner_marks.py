"""Verify paper marks across real scanner persistence and the research reader."""

from contextlib import nullcontext
import json
import sqlite3

import pytest

from forven import scanner
from forven.execution_observations import record_execution_outcome
from forven.research_missions.paper_observation import observe
from tests.mission_paper_helpers import C
from tests.test_mission_paper_observation import END, db as db

RECEIVED = "2026-12-23T02:15:00+00:00"
OPEN = "2026-12-23T01:00:00+00:00"


def _evaluate(conn: sqlite3.Connection, patch: pytest.MonkeyPatch, strategy: dict, signal: dict) -> int:
    row = {"strategy_id": C, "strategy": strategy, "signal": signal,
           "source_bar_open": signal.get("bar_time"), "source_close": 300.0}
    patch.setattr("forven.db.get_db_best_effort", lambda **kw: nullcontext(conn))
    patch.setattr(scanner, "_scan_asset_group", lambda *args: [row])
    _, results = scanner._evaluate_signal_matrix(
        {C: strategy}, {}, {}, {}, relaxed_trade_filters=True, use_live_price_for_signal_price=False,
    )
    key = results[0]["evaluation_result_id"]
    assert key is not None
    conn.execute("UPDATE scanner_signal_results SET ts=? WHERE id=?", (RECEIVED, key))
    return key


@pytest.mark.parametrize("variant", [
    "fresh", "wrong_price", "simulation", "virtual", "forced", "stale", "future", "unknown", "no_time", "live", "wrong_interval", "daemon",
])
def test_quiet_evaluation_cannot_hide_missing_bar(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, variant: str,
) -> None:
    db.execute("DELETE FROM scanner_signal_results WHERE strategy_id=? AND ts LIKE '2026-12-23T02%'", (C,))
    gap = observe(db, END)
    assert not gap["assessed_keys"]
    strategy = {"asset": "ETH", "timeframe": "1h", "stage": "paper"}
    signal = {"price": 300.0, "bar_time": OPEN, "price_source": "candle_close"}
    if variant == "wrong_price":
        signal["price"] = 299.0
    if variant == "virtual":
        monkeypatch.setattr("forven.sim.clock.is_sim_active", lambda: True)
    if variant == "stale":
        signal["bar_time"] = "2026-12-23T00:00:00+00:00"
    if variant == "future":
        signal["bar_time"] = "2026-12-23T02:00:00+00:00"
    if variant == "simulation":
        strategy["paper_test_simulation"] = True
    if variant == "forced":
        signal["forced_test_signal"] = True
    if variant == "unknown":
        strategy.pop("stage")
    if variant == "no_time":
        signal.pop("bar_time")
    if variant == "live":
        strategy["stage"] = "live_graduated"
    if variant == "wrong_interval":
        strategy["timeframe"] = "4h"
    if variant == "daemon":
        signal["price_source"] = "daemon_cache"
    key = _evaluate(db, monkeypatch, strategy, signal)
    raw, = db.execute("SELECT metrics_json FROM scanner_signal_results WHERE id=?", (key,)).fetchone()
    assert json.loads(raw)["timeframe"] == strategy["timeframe"]
    measured = observe(db, END)
    if variant == "fresh":
        assert measured["metrics"]["exposure"]["snapshots"][1]["markets"]["ETH"] == .5
        assert not measured["limitations"] and measured["issues"][0]["eligible"]
    else:
        assert not measured["assessed_keys"]
        assert any("stale marks" in msg for msg in measured["limitations"])
        if variant in ("simulation", "forced", "live", "virtual"):
            assert measured == gap


def test_unverifiable_legacy_and_duplicate_bar_do_not_add_coverage(db: sqlite3.Connection) -> None:
    db.execute("UPDATE scanner_signal_results SET metrics_json=NULL WHERE strategy_id=? AND ts LIKE '2026-12-23T02%'", (C,))
    db.execute("""INSERT INTO scanner_signal_results(strategy_id,ts,symbol,signal_type,matched,executed,price,metrics_json)
                  SELECT strategy_id,?,symbol,signal_type,matched,executed,price,metrics_json FROM scanner_signal_results
                  WHERE strategy_id=? AND ts LIKE '2026-12-23T01%'""", (RECEIVED, C))
    result = observe(db, END)
    assert result["metrics"]["regimes"]["opportunities"]["HIGH_VOL"] == 14
    assert not result["assessed_keys"]


@pytest.mark.parametrize("fallback", [False, True])
def test_forced_outcome_is_excluded_before_hashing(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, fallback: bool,
) -> None:
    before = observe(db, END)
    strategy = {"asset": "ETH", "timeframe": "1h", "stage": "paper"}
    signal = {"price": 100.0, "bar_time": OPEN, "price_source": "candle_close", "entry_signal": True}
    item = {"strategy_id": C, "strategy": strategy, "signal": signal}
    monkeypatch.setattr("forven.db.get_db_best_effort", lambda **kw: nullcontext(db))
    if not fallback:
        item["signal_result_ids"] = {"entry": _evaluate(db, monkeypatch, strategy, signal)}
    signal["forced_test_signal"] = True
    record_execution_outcome(item, {}, {"test": {"status": "OPEN", "fill_entry_price": 100}}, {}, [])
    db.execute("UPDATE scanner_signal_results SET ts=? WHERE id=(SELECT MAX(id) FROM scanner_signal_results)", (RECEIVED,))
    raw, = db.execute("SELECT metrics_json FROM scanner_signal_results ORDER BY id DESC LIMIT 1").fetchone()
    assert json.loads(raw)["forced_test_signal"] is True
    assert observe(db, END) == before


def test_disagreeing_closes_cannot_propose_concentration(db: sqlite3.Connection) -> None:
    db.execute("""INSERT INTO scanner_signal_results(strategy_id,ts,symbol,signal_type,matched,executed,price,
                   block_reason,metrics_json)
                   SELECT strategy_id,ts,symbol,signal_type,matched,executed,10,block_reason,metrics_json
                   FROM scanner_signal_results WHERE strategy_id=?""", (C,))
    report = observe(db, END)
    assert any("Conflicting close" in reason for reason in report["limitations"])
    assert not report["assessed_keys"]


@pytest.mark.parametrize(("close", "price"), [(100., 100.), (100., 300.), (100.12345678, 100.1235)])
def test_source_timestamp_and_close_come_from_input_frame(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, close: float, price: float,
) -> None:
    from datetime import datetime

    import pandas as pd

    frame = pd.DataFrame({"close": [close]}, index=pd.DatetimeIndex([OPEN]))
    monkeypatch.setattr(scanner, "fetch_candles", lambda *a, **kw: frame)
    monkeypatch.setattr(scanner, "_enrich_scan_frame", lambda f, *a: f)
    monkeypatch.setattr(scanner, "get_now", lambda: datetime.fromisoformat(RECEIVED))
    monkeypatch.setattr(scanner, "_scanner_settings", lambda: {})
    monkeypatch.setattr(scanner, "get_signal", lambda *a, **kw: {"price": price, "bar_time": "2026-12-23T00:00:00Z"})
    monkeypatch.setattr("forven.db.get_db_best_effort", lambda **kw: nullcontext(db))
    strategy = {"asset": "ETH", "timeframe": "1h", "stage": "paper"}
    db.execute("DELETE FROM scanner_signal_results WHERE ts LIKE '2026-12-23T02%' AND strategy_id=?", (C,))
    _, rows = scanner._evaluate_signal_matrix(
        {C: strategy}, {}, {}, {}, relaxed_trade_filters=True, use_live_price_for_signal_price=False,
    )
    db.execute("UPDATE scanner_signal_results SET ts=? WHERE id=?", (RECEIVED, rows[0]["evaluation_result_id"]))
    observed = observe(db, END)
    assert bool(observed["assessed_keys"]) == (price == round(close, 4))
    if price == round(close, 4):
        share = observed["metrics"]["exposure"]["snapshots"][1]["markets"]["ETH"]
        assert share == pytest.approx(close / (300 + close), abs=1e-12)


def test_normal_fallback_supplies_the_verified_close(db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    db.execute("DELETE FROM scanner_signal_results WHERE ts LIKE '2026-12-23T01%' AND strategy_id=?", (C,))
    monkeypatch.setattr("forven.db.get_db_best_effort", lambda **kw: nullcontext(db))
    tid, = db.execute("SELECT id FROM trades WHERE strategy_id=? AND opened_at=?", (C, OPEN)).fetchone()
    item = {
        "strategy_id": C, "strategy": {"asset": "ETH", "stage": "paper", "timeframe": "1h"},
        "signal": {"price": 100., "price_source": "candle_close"},
        "source_bar_open": "2026-12-23T00:00:00+00:00", "source_close": 100.,
    }
    record_execution_outcome(item, {}, {tid: {"status": "OPEN", "fill_entry_price": 100}}, {}, [])
    db.execute("UPDATE scanner_signal_results SET ts=? WHERE id=(SELECT MAX(id) FROM scanner_signal_results)", (OPEN,))
    report = observe(db, END)
    assert not report["limitations"]
    assert report["metrics"]["regimes"]["opportunities"]["HIGH_VOL"] == 14


def test_pooled_fallback_retains_virtual_clock_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from forven.sim import clock

    writes = []
    strategy = {"asset": "ETH", "timeframe": "1h", "stage": "paper"}
    item = {"strategy_id": C, "strategy": strategy, "signal": {"price": 100., "price_source": "candle_close"},
            "source_bar_open": OPEN, "source_close": 100.}
    monkeypatch.setattr(scanner, "_scan_asset_group", lambda *args: [item])
    monkeypatch.setattr("forven.db.record_signal_results", lambda rows: [1])
    monkeypatch.setattr("forven.db.record_signal_result", lambda *a, **kw: writes.append(kw))
    prior = clock.is_sim_active()
    clock.set_sim_active(True)
    try:
        _, rows = scanner._evaluate_signal_matrix(
            {C: strategy}, {}, {}, {}, relaxed_trade_filters=True, use_live_price_for_signal_price=False,
        )
        with ThreadPoolExecutor(1) as pool:
            after = {"test": {"status": "OPEN", "fill_entry_price": 100}}
            pool.submit(record_execution_outcome, rows[0], {}, after, {}, []).result()
    finally:
        clock.set_sim_active(prior)
    assert writes[0]["metrics"]["simulation"] is True
