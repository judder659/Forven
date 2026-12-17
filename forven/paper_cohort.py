"""Describe paper follow-through from stored evidence, including strategies that left.

Run with `python -m forven.paper_cohort --database PATH`. No application startup,
historical re-optimization, new validation, lifecycle write or exchange access.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any

from forven.policy import _resolve_full_sample_trade_count, resolve_profit_factor
from forven.probation import _paper_rows, _paper_sample
from forven.quick_screen_rule import explicit_slices
from forven.strategies.execution_contract import _asset
from forven.transition_evidence import (
    VISIBLE_BASELINE_SQL,
    evidence_timestamp,
    is_nonresult_validation_row,
    result_object,
)

_HORIZON = timedelta(days=30)
_ADMISSIONS = """
    WITH first_entry AS (
        SELECT strategy_id, MIN(id) AS id FROM strategy_events
        WHERE from_state='gauntlet' AND to_state='paper' GROUP BY strategy_id
    )
    SELECT e.strategy_id, e.id, e.created_at, e.details_json, d.id AS exit_id,
           d.created_at AS departed, d.to_state AS destination
    FROM first_entry f JOIN strategy_events e ON e.id=f.id
    LEFT JOIN strategy_events d ON d.id=(
        SELECT id FROM strategy_events WHERE strategy_id=e.strategy_id AND id>e.id
        AND from_state IS NOT to_state ORDER BY id LIMIT 1
    ) ORDER BY e.id
"""


def _entry_proof(
    conn: sqlite3.Connection, entry: sqlite3.Row, admitted: datetime,
) -> tuple[dict[str, Any], str] | None:
    # A later dashboard pin, parameter change, or paper recheck cannot supply
    # the original prediction. Read only the result linked at this admission.
    details = result_object(entry["details_json"]) or {}
    proof = details.get("execution_validation")
    if not isinstance(proof, dict) or proof.get("verified") is not True or proof.get("scope") == "paper_only":
        return None
    rid, contract = proof.get("result_id"), proof.get("contract")
    if (not isinstance(contract, dict) or not isinstance(rid, str) or not rid.strip()
            or not isinstance(contract.get("asset"), str) or not contract["asset"].strip()
            or not isinstance(contract.get("timeframe"), str) or not contract["timeframe"].strip()
            or type(contract.get("engine_version")) is not int or contract["engine_version"] < 1
            or contract.get("trade_mode") not in ("long_only", "short_only", "both")):
        return None
    result = conn.execute(
        f"""SELECT created_at, start_date, end_date, symbol, timeframe, config_json, metrics_json
            FROM backtest_results br
            WHERE br.strategy_id=? AND br.result_id=? AND {VISIBLE_BASELINE_SQL}""",
        (entry["strategy_id"], rid),
    ).fetchone()
    if result is None:
        return None
    config = result_object(result["config_json"]) or {}
    metrics = result_object(result["metrics_json"]) or {}
    created = evidence_timestamp(result["created_at"])
    first, last = evidence_timestamp(result["start_date"]), evidence_timestamp(result["end_date"])
    if (not created or not first or not last or not first < last <= created <= admitted
            or config.get("execution_contract") != contract
            or config.get("engine_version") != contract.get("engine_version")
            or _asset(result["symbol"]) != contract["asset"] or result["timeframe"] != contract["timeframe"]
            or is_nonresult_validation_row(metrics, config)):
        return None
    _, measured = explicit_slices(metrics)
    if not measured:
        if any(k in metrics for k in ("out_of_sample", "oos", "in_sample", "is")):
            return None
        measured = metrics
    if isinstance(measured.get("profit_factor", measured.get("pf")), bool):
        return None
    trades = _resolve_full_sample_trade_count(metrics)
    pf = resolve_profit_factor(measured)
    if not trades or pf is None or math.isnan(pf) or pf < 0:
        return None
    group = "meets_both" if trades >= 30 and pf >= 1.10 else "below_one_or_both"
    return {**contract, "result_id": rid}, group


def _net_pct(trades: list[dict[str, Any]]) -> float | None:
    if not trades:
        return None
    value = (math.prod(max(0.0, 1.0 + row["net"]) for row in trades) - 1.0) * 100.0
    return round(value, 8) if math.isfinite(value) else None


def _measure(conn: sqlite3.Connection, entry: sqlite3.Row, as_of: datetime) -> dict[str, Any]:
    out: dict[str, Any] = {"strategy_id": entry["strategy_id"], "admission_id": entry["id"]}
    start = evidence_timestamp(entry["created_at"])
    left = evidence_timestamp(entry["departed"])
    if not start or (entry["exit_id"] and (not left or left < start)):
        return {**out, "status": "uncertain_dates"}
    if as_of - start < _HORIZON:
        return {**out, "status": "under_30_days"}
    stop = start + _HORIZON
    if left and left < stop:
        stop = left
        out["early_departure"] = entry["destination"]
    proof = _entry_proof(conn, entry, start)
    if not proof:
        return {**out, "status": "unverified_admission"}
    contract, group = proof
    out.update(group=group, asset=contract["asset"], timeframe=contract["timeframe"],
               admitted=start.isoformat(), engine_version=contract.get("engine_version"))
    candidates = []
    for row in _paper_rows(conn, entry["strategy_id"], contract["asset"]):
        closed, opened = evidence_timestamp(row["closed_at"]), evidence_timestamp(row["opened_at"])
        if (closed and closed >= stop) or (opened and opened >= stop):
            continue
        # Count only ledger net returns. The live gate has a compatibility
        # fallback for old rows but this study must not silently mix in gross P&L.
        candidates.append({**dict(row), "pnl_pct": None})
    sample = _paper_sample(candidates, entry["created_at"], contract)
    matched = sample["rows"]
    out.update(matched=len(matched), mismatched=sample["confirmation"]["mismatched"],
               unresolved=sample["unresolved"])
    if sample["unresolved"]:
        return {**out, "status": "unresolved_fills"}
    if not matched:
        return {**out, "status": "no_matched_close"}
    out.update(status="measured", net_pct=_net_pct(matched), funding_flags=sum(
        (result_object(row["signal_data"]) or {}).get("funding_complete") is True for row in matched
    ))
    if out["net_pct"] is None:
        return {**out, "status": "unresolved_fills"}
    if len(matched) >= 5:
        cutoff = evidence_timestamp(matched[4]["closed_at"])
        out["first_five_net_pct"] = _net_pct(matched[:5])
        # Positions already open when the fifth close occurred are not new evidence.
        later = [r for r in matched[5:] if evidence_timestamp(r["opened_at"]) > cutoff]
        out["subsequent_net_pct"] = _net_pct(later)
    return out


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    scored = [r for r in rows if r["status"] == "measured"]
    returns = [r["net_pct"] for r in scored]
    return {
        "strategies": len(rows), "early_departures": sum("early_departure" in r for r in rows),
        "no_matched_close": sum(r["status"] == "no_matched_close" for r in rows),
        "unresolved_fills": sum(r["status"] == "unresolved_fills" for r in rows),
        "measured": len(scored), "matched_closes": sum(r["matched"] for r in scored),
        "closes_with_funding_confirmation": sum(r["funding_flags"] for r in scored),
        "positive": sum(net > 0 for net in returns), "median_net_pct": median(returns) if returns else None,
        "five_or_more": sum(r["matched"] >= 5 for r in scored),
        "ten_or_more": sum(r["matched"] >= 10 for r in scored),
        "positive_first_five_with_followup": sum(
            (r.get("first_five_net_pct") or 0) > 0 and r.get("subsequent_net_pct") is not None for r in scored
        ),
        "also_positive_after_five": sum(
            (r.get("first_five_net_pct") or 0) > 0 and (r.get("subsequent_net_pct") or 0) > 0 for r in scored
        ),
    }


def assess(database: Path, *, as_of: datetime | None = None, details: bool = False) -> dict[str, Any]:
    """Run one snapshot with one vote per first admission, even for archived strategies."""
    now = datetime.now(timezone.utc)
    as_of = as_of or now
    if as_of.tzinfo is None or as_of > now:
        raise ValueError("Use an observed, timezone-aware cutoff.")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        rows = [_measure(conn, entry, as_of) for entry in conn.execute(_ADMISSIONS)
                if (evidence_timestamp(entry["created_at"]) or as_of) <= as_of]
    groups = {name: _summarize([r for r in rows if r.get("group") == name])
              for name in ("meets_both", "below_one_or_both")}
    return {
        "as_of": as_of.isoformat(), "horizon_days": _HORIZON.days, "first_admissions": len(rows),
        "statuses": dict(Counter(r["status"] for r in rows)), "groups": groups,
        "summary": _summarize([r for r in rows if r.get("group")]),
        "interpretation": "30 confirmation trades and 1.10 profit factor. Historical paper fills only. "
                          "Early departures truncate observation. Missing fills have no return. "
                          "A recorded net return alone does not prove complete funding.",
        **({"rows": rows} if details else {}),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--details", action="store_true", help="Include one row for each first admission.")
    args = parser.parse_args()
    print(json.dumps(assess(args.database, details=args.details), allow_nan=False, indent=2))


if __name__ == "__main__":
    main()
