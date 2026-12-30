"""Keep a slow selection-only recheck bound to its following SQLite transaction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import sqlite3

from forven.db import kv_read_scope
from forven.research_missions import experiments, policy, repository as repo
from forven.research_missions.models import Blocked

_CHANGED = "The local candles or funding changed during review. Recheck the frozen inputs."


def _stamp(conn: sqlite3.Connection, plan: dict) -> str:
    """Use file identities across waits. Do not load any Parquet data under a writer."""
    from forven.data import parquet_path, symbol_to_fs, tail_path
    from forven.dataeng.revisions import _file_version, revision_path
    from forven.data_manager import FUNDING_DIR
    from forven.strategies.backtest import _dataset_symbol_candidates

    paths = {
        locate(symbol, plan["timeframe"])
        for symbol in _dataset_symbol_candidates(plan["market"])
        for locate in (parquet_path, tail_path, revision_path)
    }
    funding = []
    if plan["funding_source"] == "binance":
        paths.add(FUNDING_DIR / symbol_to_fs(plan["market"]) / "history.parquet")
    else:
        # Mirror the local hourly settlement reader. A database-wide change
        # counter would reject unrelated activity, including our reservation.
        from forven.market_data_collector import METRIC_FUNDING_RATE

        start = datetime.fromisoformat(plan["start"]) - timedelta(hours=4 * plan["warmup"] + 1)
        end = datetime.fromisoformat(plan["end"])
        funding = [tuple(row) for row in conn.execute(
            """SELECT timestamp_ms,value FROM market_data_history
               WHERE asset='BTC' AND metric_type=? AND timestamp_ms BETWEEN ? AND ?
               ORDER BY timestamp_ms LIMIT 10000""",
            (METRIC_FUNDING_RATE, int(start.timestamp() * 1000), int(end.timestamp() * 1000)),
        )]
    return repo.digest([[(str(p), _file_version(p)) for p in sorted(paths)], funding])


@dataclass(frozen=True)
class CheckedSource:
    plan_digest: str
    stamp: str | None = None
    reason: str | None = None

    def issue(self, conn: sqlite3.Connection, exp: sqlite3.Row) -> str | None:
        if self.reason:
            return self.reason
        if self.plan_digest != exp["plan_digest"]:
            return _CHANGED
        if self.stamp is None and exp["plan_json"] and policy.phase2_enabled():
            # An opt-in may have changed while the decision waited for the writer.
            plan = json.loads(exp["plan_json"])
            if plan.get("source") == "local" and "declaration" in plan:
                return _CHANGED
        if self.stamp is not None:
            try:
                plan = json.loads(exp["plan_json"])
                if repo.digest(plan) != self.plan_digest:
                    return _CHANGED
                with kv_read_scope(connection=conn):
                    experiments.verify_policy(plan)
                if self.stamp != _stamp(conn, plan):
                    return _CHANGED
            except (Blocked, OSError, RuntimeError, ValueError, TypeError, KeyError, OverflowError, sqlite3.Error):
                return _CHANGED
        return None

    def require(self, conn: sqlite3.Connection, exp: sqlite3.Row) -> None:
        if self.issue(conn, exp):
            raise Blocked("stale", _CHANGED)


def capture_local(conn: sqlite3.Connection, plan: dict, digest: str) -> CheckedSource:
    """Stamp the permitted local source before full revalidation, in either pilot."""
    if plan.get("source") != "local" or repo.digest(plan) != digest:
        raise Blocked("stale", _CHANGED)
    with kv_read_scope(connection=conn):
        experiments.verify_policy(plan)
    return CheckedSource(digest, _stamp(conn, plan))


def check(conn: sqlite3.Connection, exp: sqlite3.Row) -> CheckedSource:
    """Capture before reading. Compare again after acquiring the writer, even on recovery."""
    digest = exp["plan_digest"]
    try:
        if not exp["plan_json"] or not policy.phase2_enabled():
            return CheckedSource(digest)
        plan = json.loads(exp["plan_json"])
        if plan.get("source") != "local" or "declaration" not in plan:
            return CheckedSource(digest)
        checked = capture_local(conn, plan, digest)
        experiments.revalidate(plan, expected_digest=digest)
        checked.require(conn, exp)
        return checked
    except Blocked as exc:
        return CheckedSource(digest, reason=str(exc))
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, OverflowError, sqlite3.Error):
        return CheckedSource(digest, reason=_CHANGED)
