"""Measured price moves and local latency for the strict mainnet order journal.

Only the subset with a broker fill and a fresh, correctly ordered quote is
priced. The report never estimates a fee, a missing receipt or an unfilled
opportunity. Group totals use notionals, not averages of per-order rates.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from typing import Any

from forven.portfolio.execution import benchmarks, clean_receipt, percentile
from forven.portfolio.models import identity
from forven.portfolio.sizing import ZERO, decimal, fmt, positive


def _object(raw: object) -> dict:
    try:
        data = json.loads(raw) if isinstance(raw, str) else {}
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


@dataclass
class _Stats:
    reports: int = 0
    fills: int = 0
    partials: int = 0
    declined: int = 0
    arrivals: int = 0
    paired: int = 0
    notional: Decimal = ZERO
    covered: Decimal = ZERO
    arrival_basis: Decimal = ZERO
    decision_basis: Decimal = ZERO
    delay: Decimal = ZERO
    fill: Decimal = ZERO
    response_ms: list[Decimal] = field(default_factory=list)
    verification_ms: list[Decimal] = field(default_factory=list)

    def add(self, sample: dict) -> None:
        self.reports += 1
        self.declined += sample.get("declined", False)
        if "response_ms" in sample:
            self.response_ms.append(sample["response_ms"])
        if "notional" not in sample:
            return
        self.fills += 1
        self.partials += sample["partial"]
        self.notional += sample["notional"]
        if "verification_ms" in sample:
            self.verification_ms.append(sample["verification_ms"])
        if "fill" in sample:
            self.arrivals += 1
            self.fill += sample["fill"]
            self.covered += sample["notional"]
            self.arrival_basis += sample["arrival_basis"]
        if "delay" in sample:
            self.paired += 1
            self.delay += sample["delay"]
            self.decision_basis += sample["decision_basis"]

    def report(self) -> dict:
        def quantile(samples: list[Decimal], pct: int) -> str | None:
            value = percentile(samples, pct)
            return fmt(value) if value is not None else None

        return {
            "reports": self.reports,
            "fills": self.fills,
            "partials": self.partials,
            "declined": self.declined,
            "unknown": self.reports - self.fills - self.declined,
            "arrival_samples": self.arrivals,
            "paired_samples": self.paired,
            "filled_usd": fmt(self.notional) if self.fills else None,
            "covered_usd": fmt(self.covered) if self.fills else None,
            "fill_usd": fmt(self.fill) if self.arrivals else None,
            "fill_bps": fmt(self.fill * 10000 / self.arrival_basis)
            if self.arrivals
            else None,
            "delay_usd": fmt(self.delay) if self.paired else None,
            "delay_bps": fmt(self.delay * 10000 / self.decision_basis)
            if self.paired
            else None,
            "response_samples": len(self.response_ms),
            "median_response_ms": quantile(self.response_ms, 50),
            "p95_response_ms": quantile(self.response_ms, 95),
            "protection_samples": len(self.verification_ms),
            "p95_protection_ms": quantile(self.verification_ms, 95),
        }


def _sample(row: dict, phase: str, side: str, end: int) -> dict:
    entry = phase == "entry"
    if row["received"] is None:
        return {"declined": row["declined"]}
    if row["received"] < row["start"] or row["declined"]:
        return {}
    data = _object(row["payload"])
    if not entry and data.get("outcome") == "unfilled":
        return {"declined": True}
    if not entry and data.get("outcome") not in {"filled", "partial"}:
        return {}
    proof = clean_receipt(data if entry else data.get("execution")) or {}
    try:
        units, price = positive(proof["filled_units"]), positive(proof["fill_price"])
        requested = positive(row["requested"] if entry else data["requested_units"])
        if units > requested or (
            entry
            and (
                units != positive(row["reported_units"])
                or price != positive(row["reported_price"])
            )
        ):
            return {}
    except (KeyError, ValueError):
        return {}
    sample = {"notional": units * price, "partial": units < requested}
    submitted, ack = proof.get("submitted_ms"), proof.get("ack_ms")
    if (
        submitted is None
        or ack is None
        or not row["start"] <= submitted <= ack <= row["received"]
    ):
        return sample
    if "duration_us" in proof:
        sample["response_ms"] = Decimal(proof["duration_us"]) / 1000
    if (
        entry
        and row["verified"] is not None
        and row["received"] <= row["verified"] < end
    ):
        sample["verification_ms"] = Decimal(row["verified"] - ack)
    if entry:
        decision = _object(row["decision"])
        if decision.get("trade_id") != row["trade_id"]:
            decision = {}
    else:
        decision = {
            "decision_ms": row["start"],
            "decision_quote": proof.get("decision_quote"),
        }
    if (
        type(decision.get("decision_ms")) is not int
        or decision["decision_ms"] > submitted
    ):
        decision = {}
    metrics = benchmarks(
        {**decision, "side": side}, None, {}, [], live=True, order=proof
    )
    _, decided, arrived = metrics["stages"]
    if arrived["quote"]:
        sample.update(
            fill=decimal(metrics["costs"]["fill_usd"]),
            arrival_basis=units * positive(arrived["quote"]["mid"]),
        )
        if decided["quote"]:
            sample.update(
                delay=decimal(metrics["costs"]["delay_usd"]),
                decision_basis=units * positive(decided["quote"]["mid"]),
            )
    return sample


_ENTRIES = """
    SELECT s.trade_id,s.asset,s.side,s.account_tag,s.units AS requested,c.source,
           s.submitted_ms AS start,a.received_ms AS received,a.evidence AS payload,
           a.price AS reported_price,a.units AS reported_units,f.observed_ms AS verified,
           i.refused_ms IS NOT NULL AND i.refused_ms < :end AS declined,
           CASE WHEN b.batch_id IS NOT NULL THEN d.payload END AS decision
    FROM portfolio_strict_submissions s
    JOIN portfolio_strict_context c ON c.trade_id=s.trade_id AND s.account_tag=c.account_tag
        AND c.side=s.side AND c.asset=s.asset
    JOIN portfolio_strict_intents i ON i.trade_id=s.trade_id
    LEFT JOIN portfolio_strict_acknowledgements a ON a.trade_id=s.trade_id AND a.received_ms < :end
    LEFT JOIN portfolio_first_protection f ON f.trade_id=s.trade_id
    LEFT JOIN portfolio_decisions d ON d.decision_id=s.decision_id AND d.decision_id=c.decision_id
        AND d.asset=c.asset AND d.side=c.side AND d.strategy_id=c.strategy_id
    LEFT JOIN portfolio_batches b ON b.batch_id=d.batch_id AND b.scope=c.scope_id
        AND b.mode='observe' AND b.run_id='scanner'
    WHERE s.submitted_ms >= :start AND s.submitted_ms < :end
"""
_EXITS = """
    SELECT c.asset,c.side,c.account_tag,c.source,e.occurred_ms AS start,
           e.received_ms AS received,e.payload,0 AS declined
    FROM portfolio_events e
    JOIN portfolio_strict_context c ON c.scope_id=e.scope AND COALESCE(c.decision_id,c.trade_id)=e.subject
    WHERE e.kind='exit_report' AND e.occurred_ms >= :start AND e.occurred_ms < :end AND e.received_ms < :end
"""


def measure(conn: sqlite3.Connection, start_ms: int, end_ms: int) -> dict[str, Any]:
    """All recorded entry claims and exit reports in [start, end), by actual order side."""
    if start_ms >= end_ms:
        raise ValueError("invalid_execution_window")
    totals = {"entry": _Stats(), "exit": _Stats()}
    groups: dict[tuple[str, str, str, str, str], _Stats] = defaultdict(_Stats)
    with localcontext() as ctx:
        ctx.prec = 96
        for phase, query in (("entry", _ENTRIES), ("exit", _EXITS)):
            cursor = conn.execute(query, {"start": start_ms, "end": end_ms})
            cursor.row_factory = sqlite3.Row
            for raw in cursor:
                row = dict(raw)
                if row["side"] not in ("long", "short"):
                    totals[phase].reports += 1
                    continue
                buy = (row["side"] == "long") == (phase == "entry")
                sample = _sample(row, phase, "long" if buy else "short", end_ms)
                alias = identity("signed", "mainnet", row["account_tag"])[:16]
                key = (
                    phase,
                    row["asset"],
                    "buy" if buy else "sell",
                    row["source"],
                    alias,
                )
                groups[key].add(sample)
                totals[phase].add(sample)
        return {
            "entry": totals["entry"].report(),
            "exit": totals["exit"].report(),
            "groups": [
                {
                    "phase": phase,
                    "asset": asset,
                    "side": side,
                    "source": source,
                    "wallet": alias,
                    **stats.report(),
                }
                for (phase, asset, side, source, alias), stats in sorted(groups.items())
            ],
        }
