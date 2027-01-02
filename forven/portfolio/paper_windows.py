"""Prospective, versioned observation windows. Report queries never write."""

from __future__ import annotations
import sqlite3
from contextlib import nullcontext
from datetime import datetime, timezone
from typing import Any
from forven.portfolio.book import kv
from forven.portfolio.models import identity
from forven.portfolio.pool_access import write


def monitored_days(
    conn: sqlite3.Connection, sid: str, start: datetime | None, end: datetime
) -> int:
    if not start or start >= end:
        return 0
    # Flat paper strategies cache a completed no-signal bar. A four-hour
    # strategy can have one valid evaluation every four hours. Count an
    # interval between adjacent healthy bars only when the next scheduled
    # evaluation arrived within three scanner ticks. Never bridge a missed bar.
    from forven.market_data import INTERVAL_TO_MS

    tf = conn.execute("SELECT timeframe FROM strategies WHERE id=?", (sid,)).fetchone()
    interval = int(INTERVAL_TO_MS.get(str(tf[0]).lower(), 0) // 1000) if tf else 0
    row = conn.execute(
        """WITH observations AS (
        SELECT unixepoch(ts) AS t,CASE WHEN executed=1 OR block_reason IN
          ('no_signal','no_actionable_position_or_order') THEN 1 ELSE 0 END AS healthy
        FROM scanner_signal_results WHERE strategy_id=? AND ts>=? AND ts<=?
        ), ticks AS (SELECT t,min(healthy) AS ok FROM observations GROUP BY t),
        intervals AS (SELECT lag(t) OVER (ORDER BY t) AS prev,t,
        ok*lag(ok) OVER (ORDER BY t) AS covered FROM ticks)
        SELECT coalesce(sum(t-prev),0) FROM intervals WHERE covered AND prev<t AND
         (t-prev<=900 OR (? > 900 AND (t/?=prev/? OR (t/?=prev/?+1 AND t%?<=900))))""",
        (
            sid,
            start.astimezone(timezone.utc).isoformat(),
            end.astimezone(timezone.utc).isoformat(),
            interval,
            interval,
            interval,
            interval,
            interval,
            interval,
        ),
    ).fetchone()
    return int(row[0]) // 86400


def window(
    conn: sqlite3.Connection,
    sid: str,
    contract: dict,
    req: dict,
    sample: dict,
    days: int,
    pace: float | None,
    policy: str,
) -> dict[str, Any]:
    from forven.paper_policy import active_checkpoint

    key = "forven:pool:reviews:" + identity(sid, contract)
    old = kv(conn, key)
    need = dict(req)
    for field in ("need_trades", "need_days"):
        need[field] = max(need[field], old.get(field, 0))
    data = sample["rows"]
    current = active_checkpoint(len(data), days, need)

    def prefix(n: int) -> str:
        return identity(
            [
                (t["id"], t["closed_at"], t["net"], t["entry"], t["exit"])
                for t in data[:n]
            ]
        )

    prior = old.get("history", [])
    changed = any(
        len(data) < a["count"] or prefix(a["count"]) != a["digest"] for a in prior
    )
    last = prior[-1] if prior else {}
    if changed or (old and old["pace"] != pace):
        state = "evidence_changed"
    elif not pace or pace <= 0 or sample["unresolved"] or not current["ready"]:
        state = "pending"
    elif last.get("pass"):
        state = "passed"
    elif last.get("final"):
        state = "parked"
    elif last and (last["window"] >= current["window"] or last["count"] >= len(data)):
        state = "waiting_for_next_window"
    else:
        state = "ready"
    return {
        "key": key,
        "before": identity(old),
        "state": state,
        "history": prior,
        "pace": pace,
        "need_trades": need["need_trades"],
        "need_days": need["need_days"],
        "event": {
            "policy": policy,
            "window": current["window"],
            "skipped": [
                n for n in current["skipped_windows"] if n > last.get("window", 0)
            ],
            "count": len(data),
            "digest": prefix(len(data)),
            "final": current["exhausted"],
            "monitored_days": days,
        },
    }


def record(review: dict, passed: bool, *, conn: sqlite3.Connection | None = None) -> None:
    from forven.db import get_db_immediate
    from forven.portfolio.pool_access import policy

    with (nullcontext(conn) if conn is not None else get_db_immediate(timeout_seconds=2)) as conn:
        old = kv(conn, review["key"])
        if (
            review["state"] != "ready"
            or identity(old) != review["before"]
            or policy(conn)["version_id"] != review["event"]["policy"]
        ):
            raise ValueError("Paper evidence or policy changed")
        event = {
            **review["event"],
            "pass": passed,
            "at": datetime.now(timezone.utc).isoformat(),
        }
        write(
            conn,
            review["key"],
            {
                "pace": review["pace"],
                "need_days": review["need_days"],
                "need_trades": review["need_trades"],
                "history": [*review["history"], event],
            },
        )
