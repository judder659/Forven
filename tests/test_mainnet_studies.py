"""Frozen week studies against disposable paper records only."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

import pytest

from forven.research_missions import mainnet_evidence, mainnet_studies, paper_windows
from forven.work_budget import WorkDeadlineExceeded, work_budget
from tests.mission_paper_helpers import A, B, change_fills, seed_book


def _day(days: int, hours: int = 0) -> str:
    return (datetime(2026, 11, 1, tzinfo=timezone.utc) + timedelta(days=days, hours=hours)).isoformat(
        timespec="microseconds",
    )


@pytest.fixture
def book(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("socket.socket.connect", lambda *_: pytest.fail("No network"))
    with closing(sqlite3.connect(forven_db)) as conn, conn:
        seed_book(conn, _day(21), windows=6)
    return forven_db


def _advance(path: Path, day: int, prior: dict | None = None, *, hour: int = 0) -> dict | None:
    now = _day(day, hour)
    with closing(sqlite3.connect(path)) as conn, paper_windows.book_cache():
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        report = mainnet_evidence.measure(conn, now)
        result = mainnet_studies.advance(conn, now, report, prior)
        assert not conn.total_changes
        if result:
            assert mainnet_studies.Study.model_validate(result).model_dump() == result
        return result


def test_freezes_forward_week_and_revalidates_on_late_read(book: Path) -> None:
    study = _advance(book, 0, hour=18)
    assert study["key"] == f"paper:overlap:{A}:{B}"
    assert study["due_at"] == _day(8) and study["started_at"] == _day(0, 18)
    assert study["state"] == "waiting" and not study["options"]
    assert _advance(book, 7, study, hour=23) == study
    closed = _advance(book, 8, study)
    assert closed["state"] == "persisted" and closed["evidence_digest"] != study["evidence_digest"]
    assert "14 matched half-days" in closed["evidence"]
    assert [r["remove"] for r in closed["options"]] == [[A], [B], [A, B]]
    assert not any(r["review"] for r in closed["options"])
    assert "Keep" in closed["conclusion"]
    assert _advance(book, 11, study) == closed == _advance(book, 11, closed)
    with closing(sqlite3.connect(book)) as conn, conn:
        conn.execute("DELETE FROM scanner_signal_results WHERE ts=? AND strategy_id=?", (_day(2, 6).replace(".000000", ""), A))
    invalidated = _advance(book, 11, closed)
    assert invalidated["state"] == "unresolved" and not invalidated["options"]


def test_forward_disproof_is_distinct_from_incomplete_data(book: Path) -> None:
    study = _advance(book, 0)
    with closing(sqlite3.connect(book)) as conn, conn:
        change_fills(conn, B, start=_day(1), direction="short")
    result = _advance(book, 8, study)
    assert result["state"] == "not_repeated" and not result["options"]
    with closing(sqlite3.connect(book)) as conn, conn:
        conn.execute("DELETE FROM scanner_signal_results WHERE ts>? AND strategy_id=?", (_day(4), A))
    result = _advance(book, 8, study)
    assert result["state"] == "unresolved"
    assert _advance(book, 13, result) == result


def test_revised_discovery_or_membership_invalidates_without_reselection(book: Path) -> None:
    study = _advance(book, 0)
    altered = {**study, "evidence_digest": "0" * 64}
    assert _advance(book, 8, altered)["state"] == "unresolved"
    with closing(sqlite3.connect(book)) as conn, conn:
        conn.execute("DELETE FROM scanner_signal_results WHERE ts=? AND strategy_id=?", (_day(-10, 3).replace(".000000", ""), B))
    assert _advance(book, 8, study)["state"] == "unresolved"
    with closing(sqlite3.connect(book)) as conn, conn:
        conn.execute("INSERT INTO strategy_events(strategy_id,created_at,from_state,to_state) "
                     "VALUES(?,?,'paper','archived')", (A, _day(3)))
    assert _advance(book, 4, study)["state"] == "unresolved"


@pytest.mark.parametrize("outcome", ["persisted", "not_repeated", "unresolved"])
def test_btc_gap_uses_separate_observed_range_bars(book: Path, outcome: str) -> None:
    from tests.test_research_range_gap import seed_range_gap

    with closing(sqlite3.connect(book)) as conn, conn:
        seed_range_gap(conn)
    study = _advance(book, 0)
    assert study["key"] == "paper:gap:BTC:RANGE_BOUND"
    with closing(sqlite3.connect(book)) as conn, conn:
        if outcome == "not_repeated":
            conn.execute("""UPDATE scanner_signal_results SET metrics_json=json_set(metrics_json,
                         '$.regime','range', '$.btc_scan_regime','RANGE_BOUND')
                         WHERE symbol='BTC' AND ts LIKE '2026-11-02T01:%'""")
            conn.execute("""UPDATE trades SET signal_data=json_set(signal_data,'$.kernel_regime','RANGE_BOUND')
                         WHERE asset='BTC' AND opened_at LIKE '2026-11-02T01:%'""")
        elif outcome == "unresolved":
            conn.execute("""UPDATE scanner_signal_results SET metrics_json=json_remove(metrics_json,'$.btc_scan_regime')
                         WHERE strategy_id=? AND ts LIKE '2026-11-02T06:%'""", (A,))
    result = _advance(book, 8, study)
    assert result["state"] == outcome and not result["options"]
    if outcome == "persisted":
        assert "14 qualifying scanner bars" in result["evidence"]


def test_requires_read_only_and_verified_trigger(forven_db: Path) -> None:
    with closing(sqlite3.connect(forven_db)) as conn:
        conn.execute("BEGIN")
        with pytest.raises(ValueError, match="query-only"):
            mainnet_studies.advance(conn, _day(0), {})
        conn.execute("PRAGMA query_only=ON")
        report = mainnet_evidence.measure(conn, _day(0))
        assert mainnet_studies.advance(conn, _day(0), report) is None
        report["findings"] = [{"repeated": True, "key": "paper:overlap:A:B"}]
        assert mainnet_studies.advance(conn, _day(0), report) is None
        with pytest.raises(ValueError, match="cutoff"):
            mainnet_studies.advance(conn, _day(1), report)
        with work_budget(0), pytest.raises(WorkDeadlineExceeded):
            mainnet_studies.advance(conn, _day(0), report)


def test_paper_coverage_study_uses_full_member_denominator(book: Path) -> None:
    with closing(sqlite3.connect(book)) as conn, conn:
        conn.execute("DELETE FROM scanner_signal_results WHERE ts >= ? AND ts < ? AND strategy_id=?",
                     (_day(-5), _day(-3), A))
    study = _advance(book, 0)
    assert study["key"] == "paper:coverage" and "2 of 3" in study["control"]
    finished = _advance(book, 8, study)
    assert finished["state"] == "not_repeated" and "3 of 3" in finished["evidence"]
    assert not finished["options"]


@pytest.mark.parametrize("outcome", ["not_repeated", "persisted", "unresolved"])
def test_live_receipts_study_requires_new_matched_closes(forven_db: Path, outcome: str) -> None:
    import json

    from tests.test_research_mainnet_evidence import WALLET, _close, _receipt

    with closing(sqlite3.connect(forven_db)) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES('forven:settings',?)", (
            json.dumps({"hyperliquid_wallet": WALLET, "hyperliquid_testnet": False}),
        ))
        _close(conn, "baseline")
    study = _advance(forven_db, 0)
    assert study["key"] == "live:receipts" and "0 of 1" in study["control"]
    assert _advance(forven_db, 7, study) == study
    if outcome != "unresolved":
        with closing(sqlite3.connect(forven_db)) as conn, conn:
            _close(conn, "new-close", closed=_day(5))
            if outcome == "not_repeated":
                _receipt(conn, "new-close")
    finished = _advance(forven_db, 8, study)
    assert finished["state"] == outcome
    assert not finished["options"] and WALLET not in json.dumps(finished)
    assert _advance(forven_db, 9, finished) == finished


def test_candidate_for_review_requires_all_three_weeks_and_retained_coverage(book: Path) -> None:
    with closing(sqlite3.connect(book)) as conn, conn:
        change_fills(conn, A, returns=[-0.003, -0.002] * 42)
        change_fills(conn, B, returns=[-0.0015, -0.001] * 42)
    study = _advance(book, 0)
    assert not study["options"]
    result = _advance(book, 8, study)
    first, second, both = result["options"]
    assert first["review"] and second["review"]
    assert first["minimum_without_one_day"] > 0 and min(first["deltas"]) > 0
    assert both["lost_coverage"] and not both["review"]
    assert "Independent review" in result["conclusion"]
    with closing(sqlite3.connect(book)) as conn:
        for table in ("agent_tasks", "approvals", "research_missions", "gauntlet_workflows"):
            assert not conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
        assert conn.execute("SELECT COUNT(*) FROM strategies WHERE stage='paper'").fetchone()[0] == 3


def test_same_count_replacement_cannot_confirm_receipt_sample(forven_db: Path) -> None:
    import json

    from tests.test_research_mainnet_evidence import WALLET, _close

    with closing(sqlite3.connect(forven_db)) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES('forven:settings',?)", (
            json.dumps({"hyperliquid_wallet": WALLET, "hyperliquid_testnet": False}),
        ))
        _close(conn, "baseline")
    study = _advance(forven_db, 0)
    assert study["state"] == "waiting"
    with closing(sqlite3.connect(forven_db)) as conn, conn:
        conn.execute("UPDATE trades SET id='another' WHERE id='baseline'")
        _close(conn, "later", closed=_day(4))
    assert _advance(forven_db, 8, study)["state"] == "unresolved"


def test_later_roster_change_does_not_rewrite_settled_measurement(book: Path) -> None:
    study = _advance(book, 0)
    settled = _advance(book, 8, study)
    assert settled["state"] == "persisted"
    with closing(sqlite3.connect(book)) as conn, conn:
        conn.execute("INSERT INTO strategy_events(strategy_id,created_at,from_state,to_state) "
                     "VALUES(?,?,'paper','archived')", (B, _day(8, 1)))
    assert _advance(book, 9, settled) == settled
    assert _advance(book, 9, study) == settled


def test_mass_departures_do_not_trigger_scanner_walk(book: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.research_missions import paper_records

    with closing(sqlite3.connect(book)) as conn, conn:
        conn.executemany("""
            INSERT INTO strategy_events(strategy_id,created_at,from_state,to_state) VALUES (?,?,?,?)
        """, [(f"S{i}", _day(day), before, after) for i in range(896) for day, before, after in (
            (-9, "gauntlet", "paper"), (-3, "paper", "archived"),
        )])
    with monkeypatch.context() as patch:
        patch.setattr(paper_records, "read_book", lambda *args: pytest.fail("No per-member scanner walk"))
        study = _advance(book, 0)
        assert study["key"] == "paper:turnover" and "896 distinct" in study["control"]
    result = _advance(book, 8, study)
    assert result["state"] == "not_repeated"
    with closing(sqlite3.connect(book)) as conn, conn:
        conn.execute("UPDATE strategy_events SET created_at=? WHERE strategy_id='S101' AND to_state='archived'",
                     (_day(-1),))
    assert _advance(book, 9, result)["state"] == "unresolved"
