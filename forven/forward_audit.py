"""Operator evidence checks. Preserve the ledger, never issue an order or a verdict."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from forven.evidence_quality import stop_issue
from forven.paper_integrity import (
    compounded,
    home_problem,
    increase_hold,
    paper_window,
    retirement_reviews,
)
from forven.portfolio.pool_receipts import APPROVALS, kv
from forven.trade_payload import parse_trade_signal_data


def _return(rows: list[dict]) -> float | None:
    value = compounded(rows)
    return round(value, 4) if value is not None else None


def admissions(conn: sqlite3.Connection) -> list[dict]:
    """Compare the original pooled rule with the home leg. No retrospective gate credit."""
    result = []
    grants = (
        kv(conn, APPROVALS)
        if kv(conn, "forven:settings").get("live_allocator") == "pool"
        else {}
    )
    for s in conn.execute("""
        SELECT s.id,s.symbol,p.size_pct,p.state,p.entered_at,k.value AS container,
          (SELECT created_at FROM strategy_events WHERE strategy_id=s.id AND from_state='paper'
             AND to_state='live_graduated' AND created_at<=p.entered_at ORDER BY id DESC LIMIT 1) AS stop,
          (SELECT created_at FROM strategy_events WHERE strategy_id=s.id AND from_state!='paper'
             AND to_state='paper' AND created_at<p.entered_at ORDER BY id DESC LIMIT 1) AS start,
          (SELECT count(*) FROM trades WHERE strategy_id=s.id AND execution_type='live'
             AND status='OPEN') AS open_count
        FROM strategy_probation p JOIN strategies s ON s.id=p.strategy_id
        LEFT JOIN kv k ON k.key='forven:multi_coin:'||s.id
        WHERE p.state IN ('active','graduated','paused') ORDER BY open_count DESC,s.id"""):
        asset = str(s["symbol"] or "").upper().split("/")[0]
        saved = parse_trade_signal_data(s["container"]).get("home")
        rows = paper_window(conn, s["id"], s["start"], s["stop"])
        flagged = [r["id"] for r in rows if r["problem"]]
        grant = grants.get(s["id"]) or {}
        home = [r for r in rows if r["asset"] == asset]
        clean = [r for r in rows if r["id"] not in flagged]
        pct = _return(home)
        issues = []
        if not s["start"] or not s["stop"] or s["start"] >= s["stop"]:
            issues.append("missing_period")
        if saved and saved != asset:
            issues.append("market_changed")
        if problem := home_problem(rows, asset):
            issues.append(problem)
        if flagged:
            issues.append("suspect_exits")
        result.append(
            dict(
                strategy_id=s["id"],
                asset=asset,
                state=s["state"],
                size_pct=s["size_pct"],
                retained_pct=grant.get("size_pct")
                if grant.get("kind") == "retained"
                else None,
                increase_hold=increase_hold(conn, s["id"]),
                open_count=s["open_count"],
                start=s["start"],
                end=s["stop"],
                home_count=len(home),
                home_pct=pct,
                pooled_pct=_return(rows),
                sensitivity_pct=_return(clean),
                flagged=flagged,
                owner="operator",
                home_trade_ids=[r["id"] for r in home],
                issues=issues,
                disposition="review" if issues else "screen_only",
            )
        )
    return sorted(
        result, key=lambda r: (not r["issues"], -r["open_count"], r["strategy_id"])
    )


def audit(conn: sqlite3.Connection, now: datetime, days: int = 90) -> dict[str, Any]:
    start = (now - timedelta(days=days)).isoformat()
    issues, funding, clusters, slip = (
        [],
        defaultdict(Counter),
        Counter(),
        defaultdict(list),
    )
    shared = defaultdict(list)
    for raw in conn.execute(
        """SELECT id,strategy_id,asset,direction,entry_price,fill_entry_price,
            exit_price,fill_exit_price,execution_type,opened_at,closed_at,signal_data,entry_slippage_bps,
            exit_slippage_bps FROM trades WHERE status='CLOSED' AND closed_at>=? AND closed_at<?
            ORDER BY closed_at DESC,id""",
        (start, now.isoformat()),
    ):
        row = dict(raw)
        info = parse_trade_signal_data(row["signal_data"])
        if info.get("paper_test_simulation") or info.get("forced_test_signal"):
            continue
        if row["execution_type"] in ("paper", "paper_challenger"):
            if info.get("close_reason") == "stop_loss":
                shared[
                    row["strategy_id"],
                    row["closed_at"],
                    row["fill_exit_price"] or row["exit_price"],
                ].append((row["id"], row["asset"]))
            reason = stop_issue(row, info)
            if reason:
                issues.append(
                    dict(
                        id=row["id"],
                        strategy_id=row["strategy_id"],
                        asset=row["asset"],
                        at=row["closed_at"],
                        reason=reason,
                        entry=row["fill_entry_price"] or row["entry_price"],
                        exit=row["fill_exit_price"] or row["exit_price"],
                        direction=row["direction"],
                        stop=info.get("stop_loss_price"),
                        close_reason=info.get("close_reason"),
                        target=info.get("take_profit_price"),
                        venue=(info.get("funding_evidence") or {}).get("venue")
                        if isinstance(info.get("funding_evidence"), dict)
                        else None,
                        price_path="requires_independent_verification",
                        owner="operator",
                        disposition="excluded_pending_review",
                    )
                )
            meta = info.get("funding_evidence")
            if not isinstance(meta, dict):
                meta = {}
            key = (
                row["strategy_id"],
                meta.get("venue", "unknown"),
                meta.get("reason", "legacy"),
            )
            flag = info.get("funding_complete")
            funding[key][
                "complete"
                if flag is True
                else "missing"
                if flag is False
                else "unknown"
            ] += 1
            if flag is False:
                funding[key].setdefault("example", row["id"])
                if row["closed_at"] < (now - timedelta(days=1)).isoformat():
                    funding[key]["overdue"] += 1
        elif row["execution_type"] == "live":
            if info.get("kernel_entry_time"):
                clusters[info["kernel_entry_time"], row["direction"]] += 1
            if not (
                info.get("entry_reference_unavailable")
                or info.get("exit_reference_unavailable")
            ):
                legs = row["entry_slippage_bps"], row["exit_slippage_bps"]
                if all(isinstance(x, (int, float)) and math.isfinite(x) for x in legs):
                    amount = info.get("sizing_notional_usd")
                    band = (
                        "unknown"
                        if not isinstance(amount, (int, float))
                        else (
                            "<100"
                            if amount < 100
                            else "100-999"
                            if amount < 1000
                            else "1000+"
                        )
                    )
                    slip[row["asset"], band, info.get("close_reason")].append(sum(legs))
    for case in issues:
        case["same_exit_other_assets"] = [
            tid
            for tid, asset in shared[case["strategy_id"], case["at"], case["exit"]]
            if case["asset"] != asset
        ]
    counts = Counter()
    repeated = 0
    for row in conn.execute(
        """SELECT w.status,w.current_step_key,s.status_reason,
            (SELECT sum(max(0,attempt_count-1)) FROM gauntlet_steps WHERE workflow_id=w.id) AS repeats
            FROM gauntlet_workflows w
             LEFT JOIN strategies s ON s.id=w.strategy_id WHERE w.created_at>=? AND w.created_at<?""",
        (start, now.isoformat()),
    ):
        reason = str(row["status_reason"] or "")
        repeated += row["repeats"] or 0
        label = row["status"]
        if label == "failed_gate":
            label = "gate_" + (row["current_step_key"] or "unspecified")
        if reason.startswith("untestable:") and row["status"] not in (
            "passed",
            "cancelled",
            "blocked_operator",
        ):
            label = reason.split(":", 2)[1]
        counts[label] += 1
    return dict(
        schema_version=1,
        generated_at=now.isoformat(),
        days=days,
        owner="operator",
        authority="report_only",
        admissions=admissions(conn),
        stops=issues,
        retirement_reviews=retirement_reviews(conn, {r["id"] for r in issues}),
        workflow_counts=dict(counts),
        repeated_checks=repeated,
        clusters=len(clusters),
        clustered_closes=sum(n for n in clusters.values() if n > 1),
        funding=[
            dict(strategy_id=k[0], venue=k[1], reason=k[2], **v)
            for k, v in funding.items()
        ],
        slippage=[
            dict(
                asset=k[0],
                usd_band=k[1],
                exit=k[2],
                n=len(v),
                p90_bps=sorted(v)[math.ceil(len(v) * 0.9) - 1],
            )
            for k, v in slip.items()
        ],
    )


def recalculate(
    conn: sqlite3.Connection, now: datetime, days: int = 90
) -> dict[str, Any]:
    """Export measured history and discovery inputs without changing the live cache."""
    from forven.creation_research import feedback_from_summary
    from forven.live_attribution import (
        build_attribution_report_from_conn,
        compact_summary,
    )
    from forven.trade_accounting import trade_reports

    review = audit(conn, now, days)
    attribution = compact_summary(
        build_attribution_report_from_conn(conn, now=now, days=days)
    )
    affected = {case["strategy_id"] for case in review["stops"]}
    history = [
        row
        for row in trade_reports(conn)
        if row["strategy_id"] in affected
        and row["execution_type"] in ("paper", "paper_challenger")
    ]
    performance = feedback_from_summary(attribution, now)
    return {
        **review,
        "affected_paper_history_all_time": history,
        "attribution": attribution,
        "performance_feedback": {
            k: performance[k]
            for k in (
                "family_decay",
                "close_reason_stats",
                "overlap_pairs",
                "has_signal",
            )
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument(
        "--recalculate",
        action="store_true",
        help="Include performance and agent feedback",
    )
    parser.add_argument("--days", type=int, default=90)
    args = parser.parse_args()
    if not 1 <= args.days <= 365:
        parser.error("--days must be between 1 and 365")
    build = recalculate if args.recalculate else audit
    with closing(
        sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)
    ) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        print(
            json.dumps(
                build(conn, datetime.now(timezone.utc), args.days),
                allow_nan=False,
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
