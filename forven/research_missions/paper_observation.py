"""Deterministic paper-only measurements. No scheduling, persistence, execution or model calls."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from itertools import combinations
from statistics import fmean
import sqlite3

from forven.gauntlet.portfolio_fit import _pearson, _trade_overlap_ratio
from forven.research_missions.paper_records import Book, HOUR, WEEK, Series, stamp
from forven.research_missions.paper_scenarios import compound, daily, scenarios, underwater
from forven.research_missions.paper_windows import read_book
from forven.research_missions.repository import digest
from forven.work_budget import check_work_budget

METRIC_VERSION = "paper-week-v2"
MIN_CORRELATION = 0.8
MIN_OVERLAP = 0.7
MIN_MARKS = 24
BTC_RANGE_KEY = "gap:BTC:RANGE_BOUND"


def _cutoff(as_of: str) -> datetime:
    at = datetime.fromisoformat(as_of)
    if not at.tzinfo:
        raise ValueError("Paper cutoff must have a timezone")
    return at.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def previous(as_of: str) -> str:
    return stamp(_cutoff(as_of) - WEEK)


def _pair(a: Series, b: Series, periods: list[str], paths: dict[str, list[float]]) -> dict:
    shared = sorted(a.returns.keys() & b.returns.keys())
    days = len({i // 2 for i in shared})
    item = {
        "members": [a.sid, b.sid], "samples": len(shared), "days": days,
        "periods": [periods[i] for i in shared],
        "correlation": None, "same_side_overlap": None, "shared_loss_days": None,
        "common_drawdown_days": None, "reason": None,
    }
    if a.problems or b.problems or a.incident or b.incident:
        item["reason"] = "Unverified paper inputs. See member limitations."
    elif len(shared) < 10 or days < 5:
        item["reason"] = "Fewer than 10 matched half-days or five UTC dates."
    elif a.costs != b.costs:
        item["reason"] = "Different cost assumptions."
    else:
        item["same_side_overlap"] = min(
            _trade_overlap_ratio(a.intervals, b.intervals), _trade_overlap_ratio(b.intervals, a.intervals))
        item["correlation"] = _pearson([a.returns[i] for i in shared], [b.returns[i] for i in shared])
        if a.ready and b.ready:
            x, y = paths[a.sid], paths[b.sid]
            item["common_drawdown_days"] = len(underwater(x).keys() & underwater(y).keys())
            item["shared_loss_days"] = sum(u < 0 and v < 0 for u, v in zip(x, y, strict=True))
        else:
            item["reason"] = "Daily drawdowns require all 14 measured half-days."
        if item["correlation"] is None:
            item["reason"] = "No measurable variation in aligned net returns."
    return item


def _exposure(members: list[Series], start: datetime) -> dict:
    snapshots = []
    for hour in range(168):
        markets, sides = Counter(), Counter()
        for s in members:
            if hour in s.weights:
                side, notional = s.weights[hour]
                markets[s.market] += notional
                sides[side] += notional
        gross = sum(markets.values())
        if gross > 0:
            snapshots.append({
                "before": stamp(start + (hour + 1) * HOUR), "gross": gross,
                "markets": {k: x / gross for k, x in markets.items()},
                "sides": {k: x / gross for k, x in sides.items()},
            })
    if not snapshots or any(s.problems for s in members):
        return {"samples": 0, "reason": "Zero observed gross exposure or incomplete paper marks and positions."}
    return {
        "samples": len(snapshots), "snapshots": snapshots,
        "markets": {key: fmean(row["markets"].get(key, 0) for row in snapshots)
                    for key in sorted({s.market for s in members})},
        "sides": {key: fmean(row["sides"].get(key, 0) for row in snapshots) for key in ("long", "short")},
    }


def _comparable_regimes(s: Series) -> bool:
    return not s.unclassified and sum(s.opportunities.values()) >= 10


def _regimes(members: list[Series]) -> dict:
    opportunities = sum((s.opportunities for s in members), Counter())
    exposures = sum((s.regimes for s in members), Counter())
    unknown = sum(s.unclassified for s in members)
    reason = None
    if not members or any(s.problems or not _comparable_regimes(s) for s in members):
        reason = (f"Incomplete regime coverage. {unknown} unclassified signals. "
                  "Require ten classified opportunities per strategy and verified paper inputs.")
    return {"opportunities": dict(opportunities), "entries": dict(exposures),
            "samples": sum(opportunities.values()), "unclassified": unknown, "reason": reason}


def _btc_range(members: list[Series]) -> dict | None:
    """Count independent scanner bar closes once per market, even across strategies."""
    conditions: dict[datetime, str] = {}
    opportunities: set[datetime] = set()
    entries = 0
    for member in members:
        if member.market != "BTC":
            continue
        if (not member.ready or not member.btc_scans or member.unclassified
                or member.regimes != member.opportunities):
            return None
        entries += member.regimes["RANGE_BOUND"]
        for closed, (label, available) in member.btc_scans.items():
            if conditions.setdefault(closed, label) != label:
                return None
            if available and label == "RANGE_BOUND":
                opportunities.add(closed)
    days = len({bar.date() for bar in opportunities})
    if len(opportunities) < 10 or days < 5:
        return None
    return {
        "version": "btc-range-v1", "opportunities": len(opportunities), "days": days, "entries": entries,
        "closes": [stamp(bar) for bar in sorted(opportunities)],
    }


def _expectation(s: Series, prior: Book, matched: bool) -> dict:
    old = prior.series.get(s.sid)
    if not matched or not old or old.revision != s.revision:
        return {"reason": "No preceding paper week with the same membership and revisions."}
    if not (s.ready and old.ready):
        return {"reason": "Need two healthy weeks with 14 net-return intervals each."}
    if not _comparable_regimes(s) or not _comparable_regimes(old):
        return {"reason": "Insufficient classified scanner opportunities for a regime comparison."}
    if 5 * abs(len(s.intervals) - len(old.intervals)) > len(old.intervals):
        return {"reason": "Trade frequency differs by more than 20%."}
    for current, reference in [(s.opportunities, old.opportunities), (s.regimes, old.regimes)]:
        # Cross-multiply total variation to include exactly 20% regardless
        # of the iteration order of regimes or floating-point roundoff.
        a, b = sum(current.values()), sum(reference.values())
        distance = sum(abs(current[k] * b - reference[k] * a) for k in current.keys() | reference.keys())
        if 5 * distance > 2 * a * b:
            return {"reason": "Regime mix differs by more than 20 percentage points."}
    expected, observed = compound(daily(old)), compound(daily(s))
    return {
        "reference_start": stamp(prior.start), "reference_end": stamp(prior.end),
        "reference_trades": len(old.intervals), "observed_trades": len(s.intervals),
        "expected_net": expected, "observed_net": observed, "delta": observed - expected,
        "worse_days": sum(x < y for x, y in zip(daily(s), daily(old), strict=True)),
    }


def _issue(key: str, title: str, evidence: str, alternative: str, test: str, falsifier: str,
           route: str = "brain") -> dict:
    return {
        "key": key, "title": title, "route": route, "eligible": route == "brain",
        "evidence": evidence, "alternative": alternative, "test": test, "falsifier": falsifier,
        "stop": "Stop after one complete new week. A revision, feed break or incomplete sample is unresolved.",
    }


def _admission_replay(members: list[Series], start: datetime, healthy: bool) -> dict:
    """Compare new admissions with the established book, independently of execution lanes.

    Freeze the roles from the original admission events before looking at
    performance. A revalidation cannot turn an incumbent into a candidate.
    """
    if not healthy or any(s.admitted_at is None or s.admitted_at > start for s in members):
        return {"available": False, "reason": "A verified, uninterrupted paper week is required."}
    established = [s for s in members if s.admitted_at <= start - WEEK]
    recent = [s for s in members if s.admitted_at > start - WEEK]
    if not established or not recent:
        return {"available": False, "reason": "Need both an established member and a new admission in the prior week."}
    replay = scenarios(established, recent, [])
    if replay["available"] and replay["unmatched_challengers"]:
        return {"available": False, "reason": "New admissions need matching costs, leverage and complete receipts."}
    return {**replay, "control": [s.sid for s in established],
            "admitted_at": {s.sid: stamp(s.admitted_at) for s in recent}}


def observe(conn: sqlite3.Connection, as_of: str) -> dict:
    end = _cutoff(as_of)
    book = read_book(conn, end)
    prior = read_book(conn, book.start)
    members = [s for s in book.series.values() if not s.challenger]
    challengers = [s for s in book.series.values() if s.challenger]
    limitations = list(book.problems)
    assessed, issues = [], []
    if not members:
        limitations.append("No confirmed paper members at the cutoff.")
    for s in members:
        limitations.extend(f"{s.sid} — {problem}" for problem in sorted(s.problems))
        if len(s.returns) < 14:
            limitations.append(f"{s.sid} — {len(s.returns)}/14 measured half-days. No missing returns imputed.")
    for sid in sorted(book.departed_incidents | {s.sid for s in book.series.values() if s.incident}):
        issues.append(_issue(
            f"risk:{sid}", "Review a recorded paper risk incident",
            f"{sid} recorded a halt or unsettled reconciliation.",
            "An earlier incident may already have been reconciled.",
            "Check the existing Risk Manager and reconciliation records immediately.",
            "A confirmed resolution closes the incident.", "risk"))
    exposure = _exposure(members, book.start)
    if book.problems:
        exposure = {"samples": 0, "reason": "Paper membership is incomplete."}
    regimes = _regimes(members)
    if exposure["samples"] < MIN_MARKS:
        limitations.append("Fewer than 24 usable hourly exposure samples.")
    pairs = []
    overlap = []
    periods = [stamp(book.start + i * 12 * HOUR) for i in range(14)]
    paths = {s.sid: daily(s) for s in members if s.ready}
    for a, b in combinations(members, 2):
        check_work_budget()
        pair = _pair(a, b, periods, paths)
        pairs.append(pair)
        if pair["reason"] is None and pair["correlation"] >= MIN_CORRELATION and pair["same_side_overlap"] >= MIN_OVERLAP:
            overlap.append((a.sid, b.sid))
    replay = scenarios(members, challengers, overlap) if not book.problems else {
        "available": False, "reason": "Cohort history changed."}
    if not replay["available"]:
        limitations.append(replay["reason"])
    comparable = bool(not prior.problems and not book.problems and book.revisions == prior.revisions)
    expectations = {s.sid: _expectation(s, prior, comparable) for s in members}
    btc_range = None
    if limitations:
        issues.append(_issue(
            "coverage", "Check paper evidence before investigating performance", limitations[0],
            "A quiet strategy may need more observation time.",
            "Review the recorded scanner bars, execution terms, costs and sample maturity.",
            "A fresh complete sample removes this hold.", "operator"))
    elif not issues:
        btc_range = _btc_range(members)
        if btc_range:
            assessed.append(BTC_RANGE_KEY)
            if not btc_range["entries"]:
                issues.append(_issue(
                    BTC_RANGE_KEY, "Investigate BTC range entry coverage",
                    f"No BTC range entries across {btc_range['opportunities']} distinct classified scanner bars "
                    f"on {btc_range['days']} UTC dates.",
                    "Sitting out range conditions may be appropriate. A quiet bar does not establish a missed return.",
                    "Measure range entries in a fresh week with at least ten distinct BTC range bars on five UTC dates.",
                    "A verified BTC range entry in a comparable week. Missing classifications leave the test unresolved."))
        for pair in pairs:
            if pair["reason"] is not None:
                continue
            a, b = pair["members"]
            key = f"overlap:{a}:{b}"
            assessed.append(key)
            if (a, b) in overlap:
                issues.append(_issue(
                    key, f"Investigate shared exposure in {a} and {b}",
                    f"Net correlation {pair['correlation']:.2f} over {pair['samples']} matched half-days. "
                    f"Same-side overlap {pair['same_side_overlap']:.0%}. "
                    f"{pair['shared_loss_days']} shared loss days.",
                    "A temporary market trend can synchronize independent strategies.",
                    "Repeat the matched comparison. Simulate no change, each exclusion and both together. "
                    "Check lost coverage and seek independent review before considering removal.",
                    "Correlation below 0.80 or same-side time overlap below 70% in a complete new week."))
        for s in members:
            row = expectations[s.sid]
            if "reason" in row:
                continue
            key = f"deterioration:{s.sid}"
            assessed.append(key)
            if row["delta"] <= -0.02 and row["worse_days"] >= 5:
                issues.append(_issue(
                    key, f"Investigate paper deterioration in {s.sid}",
                    f"Weekly net changed by {row['delta']:+.2%} versus the prior matched paper week. "
                    f"{row['worse_days']} worse days out of seven.",
                    "Ordinary weekly variation could explain a short decline.",
                    "Repeat with the same revision, costs, regime mix and trade pace.",
                    "A decline below two percentage points or fewer than five worse days."))
        for dimension in ("markets", "sides"):
            for label, share in exposure[dimension].items():
                key = f"concentration:{dimension}:{label}"
                assessed.append(key)
                if share >= 0.90:
                    issues.append(_issue(
                        key, f"Investigate paper concentration in {label}",
                        f"{share:.1%} average gross share across {exposure['samples']} exposed hours.",
                        "The strategy mandate or a short trend may explain the concentration.",
                        "Check the next complete week under the same mandate and matched marks.",
                        "Average gross share below 90% in a fresh, complete week."))
    question_count = sum(i["eligible"] for i in issues)
    observation = {
        "environment": "paper", "as_of": stamp(end), "start": stamp(book.start), "end": stamp(end),
        "cohort": digest(book.revisions), "revisions": book.revisions, "members": list(book.revisions),
        "metric_version": METRIC_VERSION,
        "summary": f"{len(members)} paper strategies over 7 UTC days. "
                   f"{sum(len(s.intervals) for s in members)} verified closes. "
                   f"{question_count} research question{'s' if question_count != 1 else ''}.",
        "metrics": {
            "days": 7, "trades": sum(len(s.intervals) for s in members),
            "coverage": {s.sid: {"market": s.market, "ticks": s.ticks, "last_mark": s.last_mark,
                                 "last_close": s.last_close, "half_days": len(s.returns),
                                 "trades": len(s.intervals)} for s in members},
            "pairs": pairs, "exposure": exposure, "regimes": regimes,
            # Extend only assessable observations. Original v2 projections
            # without classified range bars retain their exact evidence IDs.
            **({"btc_range": btc_range} if btc_range else {}),
            "scenarios": replay, "expectations": expectations,
            "admission_replay": _admission_replay(members, book.start, not limitations and not any(
                s.incident for s in book.series.values())),
        },
        "limitations": limitations, "issues": issues, "assessed_keys": assessed,
    }
    # Bind the permitted projection as well as its source receipts. Repeated
    # problems can have identical labels but remove different measurements.
    observation["evidence_revision"] = digest([book.evidence, prior.evidence, observation])
    return observation
