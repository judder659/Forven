"""Read-only evidence for mainnet research, confined to the caller's SQLite snapshot."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import re
import sqlite3
import time

from forven import probation_costs as costs, receipt_archive
from forven.execution_results import COST_AMOUNT_FIELDS, _finite_amount
from forven.research_missions import paper_observation, paper_records, paper_windows, portfolio
from forven.research_missions.repository import digest
from forven.transition_evidence import evidence_timestamp
from forven.work_budget import WorkDeadlineExceeded, check_work_budget, remaining_time, work_budget

_MAX_LEDGER = 200_000
_MAX_LIVE = 8_192
_MAX_BYTES = 32 * 1024 * 1024
_MAX_CLOSES = 512
_MAX_RECEIPT_BYTES = 8 * 1024 * 1024
_LIVE_ROWS = "LOWER(COALESCE(execution_type, 'live')) LIKE 'live%'"
_DATA_ERRORS = (sqlite3.DatabaseError, ValueError, TypeError, LookupError, ArithmeticError, RecursionError)


def _finding(key: str, title: str, evidence: str, action: str, *, repeated: bool = False) -> dict:
    return {"key": key, "title": title, "evidence": evidence, "action": action, "repeated": repeated}


def _books(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """Read the same peer set and ordering as probation_costs._book in one pass.

    A lot opened long before this week can still affect shared fees and funding.
    Never verify against a truncated peer set.
    """
    if conn.execute("SELECT 1 FROM trades LIMIT 1 OFFSET ?", (_MAX_LEDGER,)).fetchone():
        raise ValueError("Ledger limit")
    count, size = conn.execute(
        f"""SELECT COUNT(*), COALESCE(SUM(bytes), 0) FROM (
            SELECT LENGTH(CAST(signal_data AS BLOB)) AS bytes FROM trades WHERE {_LIVE_ROWS} LIMIT ?
        )""", (_MAX_LIVE + 1,),
    ).fetchone()
    if count > _MAX_LIVE or size > _MAX_BYTES:
        raise ValueError("Peer limit")
    cursor = conn.execute(f"SELECT * FROM trades WHERE {_LIVE_ROWS} ORDER BY id")
    cursor.row_factory = sqlite3.Row
    books: dict[str, list[dict]] = defaultdict(list)
    for row in cursor:
        check_work_budget()
        if not isinstance(row["asset"], str) or not row["asset"].isascii():
            raise ValueError("Unknown asset")
        trade = dict(row)
        if not costs._unsent_entry(conn, trade):
            books[trade["asset"].upper()].append(trade)
    return books


def _live(
    conn: sqlite3.Connection, start: datetime, end: datetime, *, sample: list[str] | None = None,
) -> tuple[int, int, list[dict]]:
    _, testnet, account = receipt_archive.identity(conn)
    if testnet:
        raise ValueError("Wrong network")
    verified = matched = excluded = receipt_bytes = 0
    cache: dict[str, dict] = {}
    for rows in _books(conn).values():
        book = None
        for row in rows:
            check_work_budget()
            if str(row["execution_type"]).lower() != "live" or str(row["status"]).upper() != "CLOSED":
                continue
            closed = evidence_timestamp(row["closed_at"])
            if closed is None:
                raise ValueError("Unplaceable close")
            if not start <= closed < end:
                continue
            data = costs._meta(row)
            if data.get("paper_test_simulation") or data.get("forced_test_signal"):
                continue
            if (data.get("netting_account") != account or data.get("netting_close_account") != account
                    or data.get("testnet", False) is not False or data.get("close_testnet", False) is not False
                    or data.get("network", "mainnet") != "mainnet"):
                excluded += 1
                continue
            if matched >= _MAX_CLOSES:
                raise ValueError("Close limit")
            matched += 1
            if sample is not None:
                # Bind each close, including estimates. An equal-sized replacement
                # of the sample must invalidate a predeclared comparison.
                sample.append(digest(row))
            sid = row["strategy_id"] or row["strategy"]
            if (not sid or not row["id"] or not costs._reviewable(data, account)
                    or data.get("emergency_ledger_adjustment") or data.get("funding_complete", True) is not True
                    or any(data.get(k) is not None and not _finite_amount(data[k]) for k in COST_AMOUNT_FIELDS)):
                continue
            # The desk also consults an archive and resolves the account externally.
            # Only ledger receipts can be checked entirely in this read transaction.
            if sid not in cache:
                size = conn.execute("SELECT LENGTH(CAST(value AS BLOB)) FROM kv WHERE key=?",
                                    (costs._KEY + sid,)).fetchone()
                receipt_bytes += (size[0] or 0) if size else 0
                if receipt_bytes > _MAX_RECEIPT_BYTES:
                    raise ValueError("Receipt limit")
                cache[sid] = costs._stored(conn, sid)
            receipt = cache[sid].get(row["id"])
            if not receipt:
                continue
            if book is None:
                book = costs._CostBook(rows)
            source = costs._cost_source(row, book, account)
            if source and costs._valid_receipt(receipt, source):
                verified += 1
                if sample is not None:
                    sample[-1] = digest([sample[-1], receipt["checksum"]])

    findings = []
    if excluded:
        findings.append(_finding(
            "live:identity", "Check wallet attribution",
            f"{excluded} live closes could not be matched to the configured mainnet wallet at both entry and exit.",
            "Review the original entry and exit records. Keep other wallets and networks separate.",
        ))
    if matched > verified:
        findings.append(_finding(
            "live:receipts", "Check incomplete mainnet receipts",
            f"{verified} of {matched} matched closes have verified in-ledger fill and cost receipts.",
            "Compare missing receipts with the fills journal. Check fees, funding and pending reconciliation before comparing results.",
        ))
    elif not verified and not excluded:
        findings.append(_finding(
            "live:empty", "No recorded mainnet closes",
            "The completed week has no live closes to compare.",
            "Wait for a completed week with verified receipts before comparing live results.",
        ))
    return verified, matched - verified, findings


def turnover(conn: sqlite3.Connection, end: str) -> tuple[int, int, int, str] | None:
    """Count event-backed membership transitions without replaying each departed scanner."""
    cutoff = datetime.fromisoformat(end)
    start = cutoff - paper_records.WEEK
    transitions = []
    for i, row in enumerate(conn.execute("""
        SELECT id,created_at,strategy_id,to_state FROM strategy_events
        WHERE from_state IS NOT to_state AND (from_state='paper' OR to_state='paper')
    """)):
        if i % 200 == 0:
            check_work_budget()
        if i >= 100_000:
            return None
        event_id, raw, sid, target = row
        at = evidence_timestamp(raw)
        if not at or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", sid or ""):
            return None
        if at < cutoff:
            transitions.append((at, event_id, sid, target == "paper"))
    active, exits, entries = set(), set(), set()
    window = []
    for at, event_id, sid, joined in sorted(transitions):
        if joined:
            active.add(sid)
        else:
            active.discard(sid)
        if start <= at:
            (entries if joined else exits).add(sid)
            window.append((at.isoformat(), event_id, sid, joined))
    if not active and not window:
        return None
    return len(active), len(entries), len(exits), digest([end, sorted(active), window])


def _paper(conn: sqlite3.Connection, now: str, start: str, end: str) -> tuple[int | None, list[dict]]:
    changes = turnover(conn, end)
    if changes and changes[2] > paper_records.MAX_MEMBERS:
        active, entered, departed, _ = changes
        return active, [_finding(
            "paper:turnover", "Paper membership changed too much to compare returns",
            f"{entered} strategies entered and {departed} left paper during the week. "
            f"{active} remained at the cutoff. Individual scanner histories were not evaluated.",
            "Review departures and reconciliation in Operations and Risk. Wait for a comparable portfolio.",
        )]
    # A broken current week cannot support a multi-week comparison. Don't
    # read two older scanner windows just to rediscover the same limitation.
    latest_book = paper_windows.read_book(conn, datetime.fromisoformat(end))
    members = None if latest_book.problems else len(latest_book.revisions)
    if latest_book.departed_incidents or any(s.incident for s in latest_book.series.values()):
        return members, [_finding(
            "paper:risk", "Check the recorded paper incident",
            "The latest paper week recorded a halt or unsettled reconciliation.",
            "Review the existing risk and reconciliation records for a confirmed resolution.",
        )]
    changed = paper_records.membership_changed(conn, end, now)
    complete = sum(s.ready for s in latest_book.series.values() if not s.challenger)
    if members and complete == members and not changed:
        current = paper_observation.observe(conn, end)
        if not current["limitations"]:
            prior = paper_observation.observe(conn, start)
            changed = current["cohort"] != prior["cohort"]
            if not changed and not prior["limitations"]:
                return members, _repeated(prior, current)
    if latest_book.problems:
        reason = latest_book.problems[0]
    elif not members:
        reason = "No confirmed paper members at the latest cutoff."
    elif changed:
        reason = "Paper membership or strategy revisions changed between the two windows or since the cutoff."
    else:
        reason = (f"{complete} of {members} strategies have complete measurements for the latest week. "
                  "The two weeks lack comparable marks, fills, costs or revision history.")
    return members, [_finding(
        "paper:coverage", "Paper comparison needs two complete weeks",
        reason,
        "Check paper membership, scanner coverage, fills and costs. Repeat after two comparable weeks.",
    )]


def _repeated(prior: dict, current: dict) -> list[dict]:
    pairs = portfolio._pairs({**prior, "id": digest(prior)}, {**current, "id": digest(current)})
    return [
        _finding(f"paper:{issue['key']}", issue["title"],
                 f"Latest week — {issue['evidence']} Prior week — {issue['previous_evidence']}",
                 issue["test"], repeated=True)
        for issue in list(pairs.values())[:10]
    ]


def measure(conn: sqlite3.Connection, now: str) -> dict:
    """Measure the last seven completed UTC days without reading an external profile."""
    if not conn.in_transaction:
        raise ValueError("Evidence requires a read snapshot")
    cutoff = paper_observation._cutoff(now)
    end = paper_records.stamp(cutoff)
    start = paper_observation.previous(end)
    with work_budget(time.monotonic() + 8):
        check_work_budget()
        try:
            verified, unverified, findings = _live(conn, cutoff - paper_records.WEEK, cutoff)
        except _DATA_ERRORS:
            verified = unverified = None
            findings = [_finding(
                "live:unavailable", "Mainnet receipt coverage unavailable",
                "The configured wallet, network or complete bounded ledger could not be verified.",
                "Check the configured wallet and mainnet ledger before comparing live outcomes.",
            )]
        # Reserve part of the caller's deadline for the live study and for
        # publication checks. Never present an interrupted paper sample as zero.
        paper_deadline = time.monotonic() + max(0, remaining_time(8) - 2)
        conn.set_progress_handler(lambda: int(time.monotonic() >= paper_deadline), 10000)
        try:
            with work_budget(paper_deadline):
                check_work_budget()
                members, paper = _paper(conn, now, start, end)
                check_work_budget()
        except (*_DATA_ERRORS, WorkDeadlineExceeded) as exc:
            members = None
            timeout = isinstance(exc, WorkDeadlineExceeded) or time.monotonic() >= paper_deadline
            paper = [_finding(
                "paper:unavailable", "Paper observations unavailable",
                "The paper scan reached its time limit." if timeout else "The paper ledger could not be measured.",
                "Check the paper observation service and its source records.",
            )]
        finally:
            conn.set_progress_handler(None, 0)
        check_work_budget()
        if not conn.in_transaction:
            raise ValueError("Lost evidence snapshot")
    return {
        "start": start, "end": end, "live_verified": verified, "live_unverified": unverified,
        "paper_members": members, "findings": (findings + paper)[:10],
    }
