"""Historical checks use only first-stay evidence, including failed experiments."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from forven.db import get_db
from forven.paper_cohort import assess
from tests.test_paper_revalidation import _seed

_START = datetime(2025, 5, 1, tzinfo=timezone.utc)
_CUTOFF = _START + timedelta(days=30)


def _admit(c: sqlite3.Connection, sid: str, *, count: int = 30, pf: float = 1.10) -> None:
    _seed(c, sid, engine=10)
    metrics = {"total_trades": 1, "profit_factor": 10, "in_sample": {"total_trades": count - 10},
               "out_of_sample": {"total_trades": 10, "profit_factor": pf}}
    c.execute("UPDATE strategy_events SET created_at=? WHERE strategy_id=?", (_START.isoformat(), sid))
    c.execute("""UPDATE backtest_results SET created_at='2025-04-30', end_date='2025-04-29',
                 metrics_json=? WHERE strategy_id=?""", (json.dumps(metrics), sid))


def _close(c: sqlite3.Connection, sid: str, day: int, net: float | None, *, hours: int = 1,
           value_id: str = "", **metadata: Any) -> None:
    end = _START + timedelta(days=day)
    sd = {"kernel_managed": 1, "pnl_is_equity_fraction": 1, "validation_result_id": "confirmed-" + sid,
          "funding_complete": True, **metadata}
    c.execute("""INSERT INTO trades(id,strategy,strategy_id,asset,direction,status,execution_type,
                 timeframe,opened_at,closed_at,signal_data,pnl_pct,net_pnl_pct)
                 VALUES (?,?,?,'ETH','LONG','CLOSED','paper','1h',?,?,?,1.0,?)""",
              (f"{sid}-{day}-{value_id}", sid, sid, (end - timedelta(hours=hours)).isoformat(),
               end.isoformat(), json.dumps(sd), net))


def test_counts_first_stay_only_and_includes_departures(forven_db: Path) -> None:
    with get_db() as c:
        _admit(c, "S1")
        c.execute("UPDATE strategies SET stage='archived',status='archived' WHERE id='S1'")
        c.execute("""INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at) VALUES
                     ('S1','paper','paper','2025-05-02'),('S1','paper','archived','2025-05-04'),
                     ('S1','gauntlet','paper','2025-05-10')""")
        _close(c, "S1", 1, 0.10)
        _close(c, "S1", 2, -0.20)
        _close(c, "S1", 3, 1.0)
        _close(c, "S1", 11, 1.0)
        _admit(c, "S2", count=29)
        _admit(c, "S3", pf=1.09)
        _close(c, "S3", 30, 1.0)
        _close(c, "S3", 1, 1.0, hours=25)
        _close(c, "S3", 2, 1.0, validation_result_id="pinned")
        _close(c, "S3", 3, 1.0, forced_test_signal=True)
        _close(c, "S3", 4, 1.0, paper_test_simulation=True)
        _close(c, "S3", 5, 1.0)
        c.execute("UPDATE trades SET timeframe='4h' WHERE id='S3-5-'")
        _close(c, "S3", 6, 1.0)
        c.execute("UPDATE trades SET asset='BTC' WHERE id='S3-6-'")
        _close(c, "S3", 7, 1.0)
        c.execute("UPDATE trades SET direction='short' WHERE id='S3-7-'")
    original = forven_db.read_bytes()
    study = assess(forven_db, as_of=_CUTOFF, details=True)
    assert forven_db.read_bytes() == original
    assert study["first_admissions"] == 3
    assert study["statuses"] == {"measured": 1, "no_matched_close": 2}
    assert study["groups"]["meets_both"]["early_departures"] == 1
    assert study["groups"]["below_one_or_both"]["no_matched_close"] == 2
    assert study["rows"][0]["net_pct"] == -12
    assert study["rows"][2]["mismatched"] == 3
    assert "rows" not in assess(forven_db, as_of=_CUTOFF)


def test_followup_requires_new_positions_and_complete_costs(forven_db: Path) -> None:
    with get_db() as c:
        for sid in ("S1", "S2", "S3", "S4"):
            _admit(c, sid)
            for day in range(1, 6):
                _close(c, sid, day, 0.01)
            _close(c, sid, 6, 1.0, hours=25)
        _close(c, "S1", 7, -0.1)
        _close(c, "S3", 7, None)
        _close(c, "S4", 7, 1.0, funding_complete=False)
    study = assess(forven_db, as_of=_CUTOFF, details=True)
    assert study["summary"]["five_or_more"] == 2
    assert study["summary"]["positive_first_five_with_followup"] == 1
    assert study["summary"]["also_positive_after_five"] == 0
    assert study["rows"][0]["subsequent_net_pct"] == -10
    assert study["summary"]["unresolved_fills"] == 2


@pytest.mark.parametrize("field", [
    "created_at='2025-05-10'", "end_date='2025-05-20'", "symbol='LTC/USDT'",
    "metrics_json='{}'", "config_json='{}'", "deleted_at='2025-05-10'",
    """metrics_json='{"total_trades":100,"out_of_sample":null,"profit_factor":2}'""",
])
def test_invalid_or_later_reports_are_unclassified(forven_db: Path, field: str) -> None:
    with get_db() as c:
        _admit(c, "S1")
        c.execute(f"UPDATE backtest_results SET {field}")
        _close(c, "S1", 1, 0.10)
    assert assess(forven_db, as_of=_CUTOFF)["statuses"] == {"unverified_admission": 1}


def test_future_admissions_and_partial_windows_are_excluded(forven_db: Path) -> None:
    with get_db() as c:
        _admit(c, "S1")
        _admit(c, "S2")
        c.execute("UPDATE strategy_events SET created_at='2025-06-01' WHERE strategy_id='S2'")
        _close(c, "S1", 1, 0.10)
    assert assess(forven_db, as_of=_CUTOFF - timedelta(seconds=1))["statuses"] == {"under_30_days": 1}
    with pytest.raises(ValueError):
        assess(forven_db, as_of=_CUTOFF.replace(tzinfo=None))
    with pytest.raises(ValueError):
        assess(forven_db, as_of=datetime.now(timezone.utc) + timedelta(days=1))
    absent = forven_db.with_name("absent.db")
    with pytest.raises(sqlite3.OperationalError):
        assess(absent)
    assert not absent.exists()
