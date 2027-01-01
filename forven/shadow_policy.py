"""Prospective, paper-only comparison. No holdout, submission or execution path."""

from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any

from forven.experiment_lineage import PREFIX, digest
from forven.trade_payload import parse_trade_signal_data
from forven.transition_evidence import evidence_timestamp

KEY = "forven:shadow:v1:"
RULES = dict(
    days=30, dsr=0.90, normal=10, slow=5, slow_days=30, confirmation=30, pf=1.10
)


def decisions(entry: dict, score: float | None, metrics: dict) -> dict:
    allowed = entry["eligible"] is True
    trades = metrics.get("total_trades", metrics.get("trades"))
    pf = metrics.get("profit_factor")
    slow = entry["slow"]
    enough = entry["confirmation"]["matched"] >= (
        RULES["slow"] if slow else RULES["normal"]
    ) and (not slow or entry["paper_days"] >= RULES["slow_days"])
    measured = (
        type(trades) is int
        and trades >= 0
        and type(pf) in (float, int)
        and math.isfinite(pf)
    )
    return {
        "current": allowed,
        "selection_adjusted": (None if score is None else score >= RULES["dsr"])
        if allowed
        else False,
        "strict": (
            trades >= RULES["confirmation"] and pf >= RULES["pf"] if measured else None
        )
        if allowed and enough
        else False,
    }


def freeze(entry: dict, cfg: dict) -> None:
    """First ordinary readiness decision at minimum sample or day 30, including rejects."""
    from forven import probation as p
    from forven.db import get_db_best_effort
    from forven.gauntlet.deflated_sharpe import compute_live_dsr
    from forven.policy import _dsr_measurement

    n = entry["confirmation"]["matched"]
    if (
        not entry["eligible"]
        and entry["paper_days"] < 30
        and (
            n < int(entry.get("need_trades") or 5)
            or entry["paper_days"] < int(entry.get("need_days") or 0)
        )
    ):
        return
    sid = entry["strategy_id"]
    row = p._strategy_row(sid)
    start = row["stage_changed_at"]
    key = KEY + digest([sid, start])
    with get_db_best_effort(0.025) as conn:
        if conn.execute("SELECT 1 FROM kv WHERE key=?", (key,)).fetchone():
            return
    contract, error = p._binding(row)
    coin = entry["home_coin"]
    if error or not contract.get("result_id") or not coin or not start:
        return
    with get_db_best_effort(0.025) as conn:
        rows = p._paper_rows(conn, sid, coin)
        lineage = conn.execute(
            "SELECT value FROM kv WHERE key=?", (PREFIX + str(row["hypothesis_id"]),)
        ).fetchone()
    sample = p._paper_sample(rows, start, contract, admission=True)
    if sample["confirmation"] != entry["confirmation"]:
        return
    result = p._confirmation_reference(sid, contract)
    metrics = json.loads(result["metrics_json"]) if result else {}
    score = None
    if result and entry["eligible"]:
        score = _dsr_measurement(
            compute_live_dsr(
                sid,
                [r["net"] for r in sample["rows"]],
                pipeline_config=cfg,
                confirmation_result_id=contract["result_id"],
            )
        )
    record = dict(
        strategy_id=sid,
        asset=coin,
        start=start,
        frozen=p._iso(),
        rules=RULES,
        profile=digest(p.rules.settings(cfg)),
        contract=contract,
        score=score,
        matched=n,
        lineage=json.loads(lineage[0])["lineage"] if lineage else None,
        reason=[c.get("code") or c.get("key") for c in entry["failing"]],
        decisions=decisions(entry, score, metrics),
    )
    with get_db_best_effort(0.025) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO kv(key,value) VALUES (?,?)",
            (key, json.dumps(record, allow_nan=False)),
        )


def outcome(
    conn: sqlite3.Connection, record: dict, now: datetime
) -> tuple[str, float | None]:
    from forven import probation as p

    sid, contract = record["strategy_id"], record["contract"]
    start = evidence_timestamp(record["frozen"])
    end = start + timedelta(days=record["rules"]["days"])
    left = conn.execute(
        """SELECT created_at FROM strategy_events WHERE strategy_id=?
        AND from_state IN ('paper','paper_trading') AND to_state NOT IN ('paper','paper_trading')
        AND created_at>=? AND created_at<? ORDER BY created_at LIMIT 1""",
        (sid, record["frozen"], end.isoformat()),
    ).fetchone()
    if left and evidence_timestamp(left[0]) <= now:
        return "departed", None
    if now < end:
        return "observing", None
    rows = conn.execute(
        """SELECT * FROM trades WHERE strategy_id=? AND asset=? AND execution_type='paper'
        AND opened_at>? AND opened_at<? ORDER BY opened_at,id""",
        (sid, record["asset"], record["frozen"], end.isoformat()),
    ).fetchall()
    if not rows:
        return "no_observations", None
    sample = p._paper_sample(rows, record["frozen"], contract, admission=True)
    if len(sample["rows"]) != len(rows):
        return "unresolved", None
    returns = []
    for row in sample["rows"]:
        sd = parse_trade_signal_data(row["signal_data"])
        if (
            row["status"] != "CLOSED"
            or evidence_timestamp(row["closed_at"]) > end
            or sd.get("funding_complete") is not True
            or row["net_pnl_pct"] is None
        ):
            return "unresolved", None
        try:
            risk = (
                abs(row["entry"] - sd["initial_stop_price"])
                * row["size"]
                / sd["kernel_equity_at_entry"]
            )
            if not risk > 0 or not math.isfinite(risk):
                return "risk_unknown", None
            returns.append(row["net"] / risk)
        except (TypeError, KeyError, ArithmeticError):
            return "risk_unknown", None
    return "measured", sum(returns)


def summary(conn: sqlite3.Connection, now: datetime) -> dict[str, Any]:
    counts, arms, profiles = Counter(), defaultdict(Counter), Counter()
    cohort = []
    for raw in conn.execute("SELECT value FROM kv WHERE key GLOB ?", (KEY + "*",)):
        rec = json.loads(raw[0])
        status, gain = outcome(conn, rec, now)
        counts[status] += 1
        profiles[rec["profile"]] += 1
        for name, pick in rec["decisions"].items():
            row = arms[name]
            row["selected" if pick else "unknown" if pick is None else "declined"] += 1
            # Only a common measured cohort can be compared. Keep all
            # decisions in coverage even when one rule lacks a score.
            if (
                gain is not None
                and all(v is not None for v in rec["decisions"].values())
                and len(profiles) <= 1
            ):
                row["observed"] += 1
                row["sum_r"] += gain if pick else 0.0
                row["wins"] += int(pick and gain > 0)
        cohort.append(
            {
                **{
                    k: rec[k]
                    for k in (
                        "strategy_id",
                        "frozen",
                        "asset",
                        "decisions",
                        "lineage",
                        "profile",
                        "reason",
                    )
                },
                "status": status,
                "net_r": gain,
            }
        )
    if len(profiles) > 1:
        for row in arms.values():
            for key in ("observed", "sum_r", "wins"):
                row.pop(key, None)
    return dict(
        counts=counts,
        arms=dict(arms),
        profiles=profiles,
        cohorts=cohort,
        rules=RULES,
        authority="paper_only",
    )
