"""One row per observed strategy signal and version, with immutable paged receipts."""

from __future__ import annotations

import sqlite3
from collections import Counter
from decimal import Decimal
from typing import Literal

from forven.portfolio.ledger import Conflict
from forven.portfolio.models import identity
from forven.portfolio.pool_paper import DAY
from forven.portfolio.sizing import fmt

Category = Literal[
    "filled",
    "order_size",
    "authority",
    "capacity",
    "evidence",
    "pending",
    "unverified",
    "market",
]


def category(reason: str | None, outcome: str) -> Category:
    if outcome == "filled":
        return "filled"
    if reason in (
        "minimum_entry",
        "minimum_exit",
        "below_minimum",
        "zero_after_rounding",
        "normal_only",
        "below_minimum_notional",
        "below_lot",
        "below_venue_minimum",
    ):
        return "order_size"
    if reason in (
        "stale_revision",
        "expired",
        "expired_approval",
        "mandate_expired",
        "approval_required",
    ):
        return "authority"
    if reason in (
        "missing_evidence",
        "robustness_missing",
        "eligibility",
        "probation",
        "execution_verified",
    ):
        return "evidence"
    if reason in (
        "insufficient_depth",
        "depth_consumed",
        "stale_price",
        "stale_quote",
        "stale_order_inputs",
    ):
        return "market"
    if reason in (
        "insufficient_capacity",
        "risk_budget",
        "margin",
        "pool_stress",
        "insufficient_slots",
        "no_slots",
        "slots",
        "portfolio_risk_budget",
        "insufficient_margin",
        "strategy_ceiling",
    ):
        return "capacity"
    return (
        "pending" if outcome in ("proposed", "submitted", "pending") else "unverified"
    )


def _window(conn: sqlite3.Connection, scope: str, at: int) -> tuple[tuple, str]:
    scans = tuple(
        conn.execute(
            """SELECT COUNT(*),COALESCE(SUM(complete),0),MIN(as_of_ms),MAX(as_of_ms),MAX(rowid)
        FROM portfolio_batches WHERE mode='observe' AND run_id='scanner' AND scope=? AND as_of_ms BETWEEN ? AND ?""",
            (scope, at - 7 * DAY, at),
        ).fetchone()
    )
    # Published scanner batches with all decisions are inserted in one transaction.
    # A late batch in the same window forces a refresh before another page.
    return scans, identity("observed_week", scope, at, scans)


def _rows(conn: sqlite3.Connection, scope: str, at: int) -> sqlite3.Cursor:
    return conn.execute(
        """WITH raw AS (
        SELECT d.intent_id,d.decision_id,d.strategy_id,d.asset,d.outcome,d.reason,d.as_of_ms,
               d.side,d.stage,d.family,d.batch_id,
               CASE WHEN json_valid(d.payload) THEN json_extract(d.payload,'$.result_revision') END AS version,
               CASE WHEN json_valid(d.payload) THEN json_extract(d.payload,'$.timeframe') END AS timeframe
          FROM portfolio_batches b JOIN portfolio_decisions d ON b.batch_id=d.batch_id
         WHERE b.mode='observe' AND b.run_id='scanner' AND b.scope=? AND b.as_of_ms BETWEEN ? AND ?),
        observed AS (SELECT *,ROW_NUMBER() OVER(PARTITION BY intent_id,version ORDER BY (outcome='filled') DESC,
                       as_of_ms DESC,decision_id DESC) AS rn, COUNT(*) OVER(PARTITION BY intent_id,version) AS polls
                    FROM raw)
        SELECT decision_id,strategy_id,asset,outcome,reason,as_of_ms,side,stage,family,batch_id,
               version,timeframe,polls
          FROM observed WHERE rn=1 ORDER BY as_of_ms DESC,decision_id DESC""",
        (scope, at - 7 * DAY, at),
    )


def _item(row: sqlite3.Row) -> dict:
    return {
        "id": row[0],
        "strategy": row[1],
        "asset": row[2],
        "outcome": row[3],
        "reason": row[4],
        "at_ms": row[5],
        "side": row[6],
        "stage": row[7],
        "family": row[8],
        "batch_id": row[9],
        "result": row[10],
        "timeframe": row[11],
        "polls": row[12],
        "group": category(row[4], row[3]),
    }


def week(conn: sqlite3.Connection, scope: str, at: int) -> dict:
    scans, version = _window(conn, scope, at)
    groups: Counter[str] = Counter()
    examples = {}
    repeats = 0
    for row in _rows(conn, scope, at):
        group = category(row[4], row[3])
        groups[group] += 1
        repeats += row[12] - 1
        if group not in examples:
            examples[group] = _item(row)
    count = sum(groups.values())
    observed_rate = (
        fmt(Decimal(groups["filled"]) / count)
        if count
        and not (groups["pending"] or groups["unverified"] or scans[0] != scans[1])
        else None
    )
    # Without an independently registered schedule, a missing scan is indistinguishable
    # from a quiet period. Never extrapolate an observed rate to a full week.
    return {
        "from_ms": at - 7 * DAY,
        "to_ms": at,
        "version": version,
        "scans": scans[0],
        "complete": scans[1],
        "first_ms": scans[2],
        "last_ms": scans[3],
        "signals": count if scans[0] else None,
        "repeated": repeats,
        "groups": dict(groups),
        "examples": examples,
        "schedule_verified": False,
        "fill_rate": None,
        "observed_fill_rate": observed_rate,
    }


def page(
    conn: sqlite3.Connection,
    scope: str,
    at: int,
    version: str,
    group: Category | None,
    search: str,
    offset: int,
    limit: int,
) -> dict:
    if _window(conn, scope, at)[1] != version:
        raise Conflict("signal_window_changed")
    query = search.strip().casefold()
    total = 0
    rows = []
    for row in _rows(conn, scope, at):
        if group and category(row[4], row[3]) != group:
            continue
        if query and not any(
            query in str(row[k] or "").casefold() for k in (1, 2, 4, 6, 7, 8, 10, 11)
        ):
            continue
        if offset <= total < offset + limit:
            rows.append(_item(row))
        total += 1
    return {
        "scope_id": scope,
        "to_ms": at,
        "version": version,
        "group": group,
        "offset": offset,
        "limit": limit,
        "total": total,
        "rows": rows,
        "activation_allowed": False,
    }
