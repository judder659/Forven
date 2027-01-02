"""Read-side index of final scanner size refusals.

Raw evaluations also feed signal consumers. Never turn a quiet evaluation into
a tradable signal, fabricate an order, or change an immutable portfolio input.
Only the operator view folds the two observations into one result.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone

from forven.portfolio.sizing import decimal, positive

log = logging.getLogger(__name__)
_REASONS = ("below_minimum", "zero_after_rounding")


def installed(conn: sqlite3.Connection) -> bool:
    """Read-only compatibility for an operator on the pre-upgrade schema."""
    return (
        conn.execute(
            """SELECT count(*) FROM sqlite_master
           WHERE (type='view' AND name='scanner_execution_results')
              OR (type='table' AND name='portfolio_scan_refusals')"""
        ).fetchone()[0]
        == 2
    )


def results_table(conn: sqlite3.Connection, *, live: bool) -> str:
    if live and installed(conn):
        return "scanner_execution_results"
    return "scanner_signal_results"


def _timestamp(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, timezone.utc).isoformat(
        timespec="seconds"
    )


def _legacy_lot_check(item: dict) -> str | None:
    """Only classify causes proved by the saved decimal quantities."""
    if item.get("lot_check") or item.get("rounded_units") is not None:
        return None
    try:
        minimum = positive(item["minimum_units"])
        full = positive(item["full_units"])
        if full < minimum:
            return "full_short"
        if 0 < decimal(item["stage_units"]) < minimum:
            return "stage_short"
    except (KeyError, ValueError):
        pass
    return None


def _index(
    conn: sqlite3.Connection,
    at: int,
    item: dict,
    evaluation: int | None,
    *,
    historical: bool = False,
    legacy: bool = False,
    stress_hold: str | None = None,
) -> None:
    final_hold = bool(
        stress_hold and evaluation and not historical
        and item.get("outcome") == "held" and item.get("reasons") == ["portfolio_budget"]
    )
    if (
        item.get("mode") != "observe"
        or item.get("source") != "scanner"
        or (not final_hold and item.get("outcome") != "skipped")
        or item.get("trade_id")
        or item.get("filled_units")
        or item.get("side") not in ("long", "short")
    ):
        return
    reasons = item.get("reasons")
    if not final_hold and (not isinstance(reasons, list) or len(reasons) != 1 or reasons[0] not in _REASONS):
        return
    sid, symbol = item["strategy_id"], item["asset"]
    # The kernel may decide to enter after a preliminary quiet evaluation.
    # Bind that refusal to this exact row only. Existing entry outcomes and
    # exit evaluations remain authoritative, with no duplicate signal.
    if final_hold and not conn.execute(
        """SELECT 1 FROM scanner_signal_results WHERE id=? AND strategy_id=? AND symbol=?
           AND signal_type='evaluate' AND matched=0 AND executed=0 AND block_reason='no_signal'""",
        (evaluation, sid, symbol),
    ).fetchone():
        return
    price = None
    try:
        price = float(positive(item.get("reference_price")))
    except ValueError:
        pass
    decided = item.get("decision_ms")
    ts = _timestamp(decided if type(decided) is int and decided >= at else at)
    if historical:
        # v1 did not retain an evaluation ID. Match only a unique raw result
        # immediately preceding this live pass. Never infer one by candle.
        possible = conn.execute(
            """SELECT id FROM scanner_signal_results
               WHERE strategy_id=? AND symbol=? AND ts BETWEEN ? AND ? LIMIT 2""",
            (sid, symbol, _timestamp(at - 60_000), _timestamp(at)),
        ).fetchall()
        evaluation = possible[0][0] if len(possible) == 1 else None
    # The view can replace a quiet or unexecuted entry evaluation only. An
    # exit on the very same scan remains a separate, visible event.
    metrics = json.dumps(
        {
            "direction": item["side"],
            "outcome": "blocked",
            "trade_ids": [],
            "portfolio_decision_id": item["decision_id"],
            "intent_id": item["intent_id"],
        }
    )
    conn.execute(
        """INSERT INTO portfolio_scan_refusals
           (decision_id,evaluation_id,strategy_id,symbol,ts,price,reason,metrics_json,legacy_lot_check)
           VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(decision_id) DO NOTHING""",
        (
            item["decision_id"],
            evaluation,
            sid,
            symbol,
            ts,
            price,
            stress_hold if final_hold else reasons[0],
            metrics,
            _legacy_lot_check(item) if legacy else None,
        ),
    )


def record(
    conn: sqlite3.Connection,
    at: int,
    decisions: list[dict],
    evaluations: dict[str, int],
    stress_holds: dict[str, str] | None = None,
) -> None:
    """Keep an optional display failure from rolling back the evidence."""
    conn.execute("SAVEPOINT scanner_display")
    try:
        for item in decisions:
            _index(
                conn, at, item, evaluations.get(item["strategy_id"]),
                stress_hold=(stress_holds or {}).get(item["decision_id"]),
            )
    except (sqlite3.Error, ValueError, TypeError, KeyError, OverflowError, OSError):
        conn.execute("ROLLBACK TO scanner_display")
        log.warning("Could not index scanner refusals for display", exc_info=True)
    finally:
        conn.execute("RELEASE scanner_display")


def install(conn: sqlite3.Connection) -> None:
    """Install the operator view and backfill v1 scanner receipts once."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS portfolio_scan_refusals(
            id INTEGER PRIMARY KEY, decision_id TEXT NOT NULL UNIQUE
                REFERENCES portfolio_decisions(decision_id) ON DELETE CASCADE,
            evaluation_id INTEGER, strategy_id TEXT NOT NULL, symbol TEXT NOT NULL,
            ts TEXT NOT NULL, price REAL, reason TEXT NOT NULL, metrics_json TEXT NOT NULL,
            legacy_lot_check TEXT)"""
    )
    conn.execute("""CREATE INDEX IF NOT EXISTS portfolio_refusal_strategy
                    ON portfolio_scan_refusals(strategy_id, ts)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS portfolio_refusal_evaluation
                    ON portfolio_scan_refusals(evaluation_id) WHERE evaluation_id IS NOT NULL""")
    conn.execute(
        """CREATE VIEW IF NOT EXISTS scanner_execution_results AS
           SELECT id,ts,strategy_id,symbol,signal_type,matched,executed,price,adx,
                  match_reason,block_reason,metrics_json
           FROM scanner_signal_results r
           WHERE NOT (r.executed=0 AND
                ((r.signal_type='evaluate' AND r.matched=0 AND COALESCE(r.block_reason,'')='no_signal')
                 OR (r.signal_type='entry' AND r.matched=1))
                AND EXISTS (SELECT 1 FROM portfolio_scan_refusals s
                    WHERE s.evaluation_id=r.id AND s.strategy_id=r.strategy_id AND s.symbol=r.symbol))
           UNION ALL
           SELECT -id,ts,strategy_id,symbol,'entry',1,0,price,NULL,'sizing',reason,metrics_json
           FROM portfolio_scan_refusals"""
    )
    for at, payload, legacy, batch, reason, *columns in conn.execute(
        """SELECT b.as_of_ms,d.payload,
                  CASE WHEN json_valid(b.summary)
                       THEN json_type(b.summary,'$.observation_groups') IS NULL ELSE 0 END,
                  d.batch_id, d.reason, d.decision_id, d.intent_id, d.strategy_id, d.asset, d.side
           FROM portfolio_decisions d
           JOIN portfolio_batches b USING(batch_id)
           WHERE b.mode='observe' AND b.run_id='scanner' AND d.outcome='skipped'
           AND d.reason IN (?,?)""",
        _REASONS,
    ):
        try:
            item = json.loads(payload)
            fields = ("decision_id", "intent_id", "strategy_id", "asset", "side")
            if (
                not isinstance(item, dict)
                or item.get("batch_id", batch) != batch
                or item.get("reasons") != [reason]
                or any(not isinstance(value, str) or not value for value in columns)
                or [item.get(field) for field in fields] != columns
            ):
                raise ValueError("Inconsistent historical decision")
            _index(conn, at, item, None, historical=True, legacy=bool(legacy))
        except (ValueError, TypeError, KeyError, OverflowError, OSError):
            log.warning("Skipped malformed historical sizing receipt")
