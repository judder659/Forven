"""One predeclared, advisory paper study per mainnet observation grant."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import sqlite3
from typing import Annotated, Literal

from pydantic import Field

from forven.research_missions.journal import digest
from forven.research_missions.models import Request
from forven.work_budget import check_work_budget

_Sid = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
_Finite = Annotated[float, Field(allow_inf_nan=False)]
_RULE = "mainnet-paper-forward-v1"


class Option(Request):
    remove: list[_Sid] = Field(min_length=1, max_length=2)
    deltas: list[_Finite] = Field(min_length=3, max_length=3)
    minimum_without_one_day: _Finite
    drawdown_change_max: _Finite
    lost_coverage: list[str] = Field(max_length=64)
    review: bool


class Study(Request):
    key: str = Field(max_length=180, pattern=r"^(paper:[A-Za-z0-9:_.-]+|live:receipts)$")
    title: str = Field(min_length=1, max_length=180)
    control: str = Field(min_length=1, max_length=300)
    test: str = Field(min_length=1, max_length=480)
    started_at: str = Field(max_length=40)
    due_at: str = Field(max_length=40)
    evidence_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    state: Literal["waiting", "persisted", "not_repeated", "unresolved"]
    evidence: str = Field(min_length=1, max_length=600)
    conclusion: str = Field(min_length=1, max_length=300)
    options: list[Option] = Field(default_factory=list, max_length=3)


def _utc(value: str) -> datetime:
    at = datetime.fromisoformat(value)
    if not at.tzinfo:
        raise ValueError("A UTC observation timestamp is required.")
    return at.astimezone(timezone.utc)


def _day(value: datetime, offset: int = 0) -> str:
    start = value.replace(hour=0, minute=0, second=0, microsecond=0)
    return (start + timedelta(days=offset)).isoformat(timespec="microseconds")


def _week(conn: sqlite3.Connection, end: str) -> dict:
    from forven.research_missions.paper_observation import observe

    check_work_budget()
    week = observe(conn, end)
    return {**week, "id": digest(week)}


def _incomplete(week: dict) -> bool:
    return bool(week["limitations"] or any(item["route"] == "risk" for item in week["issues"]))


def _hold(study: Study, reason: str) -> dict:
    return study.model_dump() | {
        "state": "unresolved", "evidence": reason, "options": [],
        "conclusion": "Keep the portfolio unchanged. This study cannot substitute a later week.",
    }


def _declare(issue: dict, started: datetime) -> Study:
    # The day of selection is excluded even when a check happens near midnight.
    control = issue["control"]
    if issue["key"].startswith("overlap:"):
        control = "Keep all paper strategies and equal daily capital per slot. Omitted and reserved slots stay in cash."
    return Study(
        key="paper:" + issue["key"], title=issue["title"], control=control,
        test=f"{issue['test']} Disproof — {issue['falsifier']}",
        started_at=started.isoformat(timespec="microseconds"), due_at=_day(started, 8),
        evidence_digest=digest([_RULE, started.isoformat(), issue["key"], issue["prior_id"], issue["current_id"]]),
        state="waiting", evidence=f"First week — {issue['previous_evidence']} Second week — {issue['evidence']}",
        conclusion=f"Waiting for seven complete UTC days starting {_day(started, 1)[:10]}.",
    )


def _summary(issue: dict, future: dict) -> str:
    metrics = future["metrics"]
    key = issue["key"]
    if key == "gap:BTC:RANGE_BOUND":
        gap = metrics["btc_range"]
        return (f"{gap['entries']} BTC range entries across {gap['opportunities']} qualifying scanner bars "
                f"on {gap['days']} UTC dates. A gap alone cannot establish missed profit.")
    if key.startswith("overlap:"):
        pair = next(row for row in metrics["pairs"] if row["members"] == key.split(":")[1:])
        return (f"{pair['samples']} matched half-days, net correlation {pair['correlation']:.2f}, "
                f"same-side overlap {pair['same_side_overlap']:.0%}, {pair['shared_loss_days']} shared loss days.")
    if key.startswith("deterioration:"):
        result = metrics["expectations"][key.split(":")[1]]
        return f"Net return changed by {result['delta']:+.2%} with {result['worse_days']} worse days out of seven."
    _, dimension, name = key.split(":")
    exposure = metrics["exposure"]
    return f"{exposure[dimension][name]:.1%} gross share across {exposure['samples']} exposed hours."


def _settle(study: Study, issue: dict, weeks: list[dict]) -> dict:
    from forven.research_missions import overlap_study, portfolio

    future = weeks[-1]
    outcome = portfolio._outcome(issue, weeks[1], future)
    if _incomplete(future) or outcome == "unresolved":
        return _hold(study, "The predeclared week lacks comparable, complete paper evidence.")
    evidence = f"Follow-up — {_summary(issue, future)}"
    options = []
    if outcome == "not_repeated":
        conclusion = "The issue did not recur in the selected week. Keep the portfolio unchanged."
    elif issue["key"].startswith("overlap:"):
        comparison = overlap_study.alternatives(issue["key"], weeks)
        if comparison is None:
            return _hold(study, "The unchanged control or an exclusion could not be measured on every week.")
        options = comparison["options"]
        conclusion = comparison["conclusion"]
        controls = [w["metrics"]["scenarios"]["rows"][0]["net"] for w in weeks]
        evidence += " Unchanged weekly net returns in order — " + ", ".join(f"{v:+.2%}" for v in controls) + "."
    else:
        conclusion = "The issue recurred. Review the evidence independently before considering a change."
    result = study.model_dump() | {
        "state": outcome, "options": options, "conclusion": conclusion, "evidence": evidence,
        "evidence_digest": digest([study.evidence_digest, future["id"], outcome, options]),
    }
    return Study.model_validate(result).model_dump()


def _coverage_sample(conn: sqlite3.Connection, key: str, end: str) -> tuple[int, int, str, str] | None:
    """Use verified counts only. A missing denominator is never a clean week."""
    from forven.research_missions import mainnet_evidence, paper_records, paper_windows

    cutoff = _utc(end)
    if key == "live:receipts":
        try:
            sample: list[str] = []
            good, missing, findings = mainnet_evidence._live(conn, cutoff - paper_records.WEEK, cutoff, sample=sample)
        except mainnet_evidence._DATA_ERRORS:
            return None
        if not (good + missing):
            return None
        return good, good + missing, digest([end, good, missing, findings, sorted(sample)]), "matched closes"

    book = paper_windows.read_book(conn, cutoff)
    if (not book.revisions or book.problems or book.departed_incidents
            or any(member.incident for member in book.series.values())):
        return None
    complete = sum(book.series[sid].ready for sid in book.revisions)
    return complete, len(book.revisions), book.evidence, digest(book.revisions)


def _coverage(
    conn: sqlite3.Connection, key: str, started: datetime, saved: Study | None,
) -> dict | None:
    live = key == "live:receipts"
    unit = "matched closes with verified ledger receipts" if live else "paper members with complete marks, costs and 14 measured half-days"
    baseline = _coverage_sample(conn, key, _day(started))
    if baseline is None or baseline[0] == baseline[1]:
        return _hold(saved, "The original coverage shortfall cannot be verified.") if saved else None
    declaration = Study(
        key=key, title="Check mainnet receipt coverage" if live else "Check paper measurement coverage",
        control=f"Last complete week before selection. {baseline[0]} of {baseline[1]} {unit}.",
        test=f"Check seven new UTC days for 100% coverage of {unit}. An empty sample is inconclusive.",
        started_at=started.isoformat(timespec="microseconds"), due_at=_day(started, 8),
        evidence_digest=digest([_RULE, started.isoformat(), key, baseline]), state="waiting",
        evidence=f"{baseline[1] - baseline[0]} of {baseline[1]} lack complete evidence.",
        conclusion=f"Waiting for seven complete UTC days starting {_day(started, 1)[:10]}.",
    )
    if not saved:
        return declaration.model_dump()
    if saved.state == "waiting" and saved != declaration:
        return _hold(saved, "The original coverage sample changed.")
    fresh = _coverage_sample(conn, key, declaration.due_at)
    if fresh is None or fresh[3] != baseline[3]:
        return _hold(saved, "No comparable coverage sample is available for the predeclared week.")
    incomplete = fresh[0] < fresh[1]
    result = declaration.model_dump() | {
        "state": "persisted" if incomplete else "not_repeated",
        "evidence": f"Follow-up — {fresh[0]} of {fresh[1]} {unit}.",
        "evidence_digest": digest([declaration.evidence_digest, fresh]),
        "conclusion": ("Coverage is still incomplete. Review the underlying records." if incomplete else
                       "This sample met the coverage target. It does not establish strategy quality."),
    }
    if saved.state != "waiting" and result != saved.model_dump():
        return _hold(saved, "The original coverage evidence changed.")
    return result


def _turnover(conn: sqlite3.Connection, started: datetime, saved: Study | None) -> dict | None:
    from forven.research_missions import mainnet_evidence, paper_records

    limit = paper_records.MAX_MEMBERS
    baseline = mainnet_evidence.turnover(conn, _day(started))
    if not baseline or baseline[2] <= limit:
        return _hold(saved, "The original departure evidence changed.") if saved else None
    declared = Study(
        key="paper:turnover", title="Check whether high paper turnover continues",
        control=f"{baseline[2]} distinct strategies left paper in the last seven completed UTC days.",
        test=f"Do more than {limit} strategies leave paper during the next seven full UTC days? "
             "This measures portfolio churn only. It cannot establish performance or justify removing a strategy.",
        started_at=started.isoformat(timespec="microseconds"), due_at=_day(started, 8),
        evidence_digest=digest([_RULE, started.isoformat(), baseline, limit]), state="waiting",
        evidence=f"{baseline[1]} strategies entered paper. {baseline[0]} were present at the cutoff.",
        conclusion=f"Waiting for seven complete UTC days starting {_day(started, 1)[:10]}.",
    )
    if not saved:
        return declared.model_dump()
    if saved.state == "waiting" and saved != declared:
        return _hold(saved, "The original paper roster changed.")
    future = mainnet_evidence.turnover(conn, declared.due_at)
    if not future:
        return _hold(saved, "A complete follow-up roster was unavailable.")
    repeated = future[2] > limit
    result = declared.model_dump() | {
        "state": "persisted" if repeated else "not_repeated",
        "evidence": f"{future[1]} strategies entered paper, {future[2]} departed and {future[0]} remained at the cutoff.",
        "conclusion": "Review the recorded reasons for continued high turnover." if repeated else
                      "Turnover returned within the review limit. Check coverage before comparing performance.",
        "evidence_digest": digest([declared.evidence_digest, future]),
    }
    if saved.state != "waiting" and result != saved.model_dump():
        return _hold(saved, "The recorded roster evidence changed.")
    return result


def advance(
    conn: sqlite3.Connection, now: str, report: dict, prior: Study | dict | None = None,
) -> dict | None:
    """Recompute from the caller's snapshot. The caller owns grant matching and durable publication."""
    from forven.research_missions import paper_records, portfolio

    if not conn.in_transaction or not conn.execute("PRAGMA query_only").fetchone()[0]:
        raise ValueError("A query-only snapshot is required.")
    check_work_budget()
    at = _utc(now)
    saved = Study.model_validate(prior) if prior is not None else None
    if saved and saved.state == "unresolved":
        return saved.model_dump()
    if report["end"] != _day(at) or report["start"] != _day(at, -7):
        raise ValueError("The current report cutoff is required.")
    if saved:
        started = _utc(saved.started_at)
        keys = [saved.key]
        if started > at or saved.due_at != _day(started, 8):
            return _hold(saved, "The original study dates could not be verified.")
    else:
        started = at
        keys = [f["key"] for f in report["findings"]
                if f["repeated"] is True and f["key"].startswith("paper:")]
        if not keys:
            present = {f["key"] for f in report["findings"]}
            keys = [k for k in ("live:receipts", "paper:turnover", "paper:coverage") if k in present]
            if not keys:
                return None
    # The historical result concerns [selection, due). Today's incidents still
    # appear on the current report, independently of that frozen comparison.
    due = _utc(_day(started, 8))
    through = min(at, due - timedelta(microseconds=1)).isoformat(timespec="microseconds")
    if keys[0] not in ("live:receipts", "paper:turnover") and (paper_records.membership_changed(conn, _day(started), through)
            or (at < due and any(f["key"] == "paper:risk" for f in report["findings"]))):
        return _hold(saved, "Paper membership, revisions or risk status changed.") if saved else None
    if saved and at < _utc(saved.due_at):
        if saved.state != "waiting":
            return _hold(saved, "The forward week is incomplete.")
        return saved.model_dump()
    if keys[0] == "paper:turnover":
        return _turnover(conn, started, saved)
    if keys[0] in ("live:receipts", "paper:coverage"):
        return _coverage(conn, keys[0], started, saved)
    # Only rematerialize discovery windows at selection and settlement. The report
    # and these reads share the caller's bounded paper book cache.
    current = _week(conn, _day(started))
    earlier = _week(conn, _day(started, -7))
    pairs = {} if _incomplete(current) or _incomplete(earlier) else portfolio._pairs(earlier, current)
    issue = next((p for p in pairs.values() if "paper:" + p["key"] in keys), None)
    if not issue:
        return _hold(saved, "The original paper issue could not be verified.") if saved else None
    declared = _declare(issue, started)
    if not saved:
        return declared.model_dump()
    if saved.state == "waiting" and saved != declared:
        return _hold(saved, "The discovery evidence or original question changed.")
    result = _settle(declared, issue, [earlier, current, _week(conn, declared.due_at)])
    check_work_budget()
    if saved.state != "waiting" and result != saved.model_dump():
        return _hold(saved, "A correction invalidated the original comparison.")
    return result
