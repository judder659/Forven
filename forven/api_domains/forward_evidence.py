"""Operator read model. Historical sensitivities and proposals never grant eligibility."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from forven import (
    paper_panel,
    alpha_studies,
    experiment_lineage,
    forward_audit,
    funding_review,
    live_attribution,
    shadow_policy,
)
from forven.api_domains.trading_journal import build_fills
from forven.portfolio.read_model import read
from forven.portfolio.quality import measure
from forven.transition_evidence import evidence_timestamp


def _saved(conn: sqlite3.Connection, key: str) -> dict:
    row = conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def _desk(fills: dict, start: datetime, now: datetime) -> dict:
    counts, gaps = Counter(), Counter()
    totals = defaultdict(float)
    outstanding = []
    for row in fills["fills"]:
        at = evidence_timestamp(row["closed_at"])
        if row["status"] != "CLOSED" or not at or not start <= at < now:
            continue
        value = row.get("net_pnl_usd")
        if row["measurement_status"] == "complete" and value is not None:
            label = "measured"
        else:
            value = (row.get("reconstruction") or {}).get("estimated_pnl_usd")
            label = "estimated" if value is not None else "unknown"
            reason = row.get("net_gap") or "unresolved"
            gaps[reason] += 1
            outstanding.append(
                dict(
                    id=row["id"],
                    strategy_id=row["strategy_id"],
                    reason=reason,
                    age_days=(now - at).days,
                    category=label,
                )
            )
        counts[label] += 1
        if value is not None:
            totals[label] += value
    return dict(
        counts=counts,
        usd=dict(totals),
        gaps=gaps,
        unresolved=outstanding,
        truncated=fills["truncated"],
    )


def _research(
    conn: sqlite3.Connection, start: datetime, now: datetime, cohort: list
) -> dict:
    # Use a common creation cohort. Include time spent producing failed ideas.
    rows = conn.execute(
        """SELECT id,started_at,completed_at FROM agent_tasks WHERE type='generate_strategies'
        AND created_at>=? AND created_at<?""",
        (start.isoformat(), (now - timedelta(days=30)).isoformat()),
    ).fetchall()
    seconds = 0.0
    ids = set()
    for row in rows:
        first, last = (
            evidence_timestamp(row["started_at"]),
            evidence_timestamp(row["completed_at"]),
        )
        if first and last and first < last <= now:
            seconds += (last - first).total_seconds()
            ids.add(str(row["id"]))
    assigned = {}
    for r in conn.execute(
        """SELECT s.id,k.value FROM strategies s JOIN kv k ON k.key=?||s.hypothesis_id""",
        (experiment_lineage.PREFIX,),
    ):
        if str(json.loads(r["value"]).get("task_id")) in ids:
            assigned[r["id"]] = True
    firsts = {}
    for c in sorted(cohort, key=lambda r: r["frozen"]):
        if c["lineage"] and c["strategy_id"] in assigned:
            firsts.setdefault(c["lineage"], c)
    measured = [c for c in firsts.values() if c["status"] == "measured"]
    winners = sum(c["net_r"] > 0 for c in measured)
    # Cap diagnostic work. Never truncate the underlying trial ledger.
    samples = defaultdict(list)
    pairs = 0
    for (
        row
    ) in conn.execute("""SELECT key,value FROM kv WHERE key GLOB 'forven:behavior:*'
       ORDER BY updated_at DESC LIMIT 201"""):
        item = json.loads(row[1])
        bucket = samples[
            item["start"], item["end"], item.get("market"), item.get("timeframe")
        ]
        for other in bucket:
            score = experiment_lineage.overlap(item, other)
            if score and min(score.values()) >= 0.8:
                pairs += 1
        bucket.append(item)
    return dict(
        task_hours=seconds / 3600,
        tasks_timed=len(ids),
        tasks=len(rows),
        profitable_lineages=winners,
        measured=len(measured),
        declared_lineages=len(firsts),
        similar_pairs=pairs,
        per_hour=winners * 3600 / seconds
        if seconds and measured and len(ids) == len(rows)
        else None,
    )


def report(days: int = 90) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    with read() as conn:
        audit = forward_audit.audit(conn, now, days)
        saved = _saved(conn, live_attribution.SUMMARY_KV_KEY)
        if saved.get("schema_version") != live_attribution.SUMMARY_SCHEMA_VERSION:
            saved = {}
        studies = _saved(conn, alpha_studies.KEY)
        paper = _saved(conn, paper_panel.KEY)
        policies = shadow_policy.summary(conn, now)
        research = _research(conn, start, now, policies["cohorts"])
        receipts = measure(
            conn, int(start.timestamp() * 1000), int(now.timestamp() * 1000)
        )
        quotes = Counter()
        for raw in conn.execute(
            """SELECT d.payload FROM portfolio_decisions d JOIN portfolio_batches b
            USING(batch_id) WHERE b.mode='observe' AND d.as_of_ms>=? AND d.as_of_ms<?""",
            (int(start.timestamp() * 1000), int(now.timestamp() * 1000)),
        ):
            d = json.loads(raw[0])
            quotes["candidates"] += 1
            for field in (
                "first_quote",
                "decision_quote",
                "delayed_quote",
                "venue_context",
            ):
                quotes[field] += int(bool(d.get(field)))
            quotes["arrival_quote"] += int(
                bool((d.get("execution") or {}).get("arrival_quote"))
            )
            quotes["refused_or_skipped"] += int(d.get("outcome") in ("held", "skipped"))
    return {
        **audit,
        "desk": _desk(build_fills("live", limit=5000), start, now),
        "baseline": {
            k: saved.get(k)
            for k in ("generated_at", "window_days", "baseline_coverage")
        },
        "paper": paper or None,
        "studies": studies or None,
        "policies": policies,
        "research": research,
        "quotes": quotes,
        "execution": {phase: receipts[phase] for phase in ("entry", "exit")},
    }


def retry(trade_id: str) -> dict:
    with read() as conn:
        return funding_review.proposal(conn, trade_id)
