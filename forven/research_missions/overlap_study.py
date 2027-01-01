"""Read-only evaluation of a frozen paper issue and its optional local control."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import sqlite3

from forven.db import get_db
from forven.research_missions import portfolio, repository as repo
from forven.research_missions.models import Blocked, MissionError


def alternatives(key: str, weeks: list[dict]) -> dict | None:
    """Compare exactly the two singles and their joint exclusion, keeping cash fixed."""
    parts = key.split(":")
    if len(parts) != 3 or parts[0] != "overlap":
        return None
    a, b = parts[1:]
    rows = []
    for week in weeks:
        scenarios = week["metrics"]["scenarios"]
        if not scenarios["available"]:
            return None
        choices = {tuple(sorted(r["remove"])): r for r in scenarios["rows"] if not r["add"]}
        if any(pair not in choices for pair in ((), (a,), (b,), tuple(sorted((a, b))))):
            return None
        rows.append(choices)
    if len(rows) != 3:
        return None
    results = []
    for pair in ((a,), (b,), tuple(sorted((a, b)))):
        tests = [group[pair] for group in rows]
        lost = sorted({k for r in tests for k in r["lost_coverage"]})
        worst = min(r["leave_one_day_out_delta"][0] for r in tests)
        risk = max(group[pair]["max_drawdown"] - group[()]["max_drawdown"] for group in rows)
        results.append({
            "remove": list(pair), "deltas": [r["delta"] for r in tests],
            "minimum_without_one_day": worst, "lost_coverage": lost, "drawdown_change_max": risk,
            "review": not lost and risk <= 0 and worst > 0 and all(r["delta"] > 0 for r in tests),
        })
    return {
        "windows": [{"start": w["start"], "end": w["end"], "id": w["id"]} for w in weeks],
        "options": results, "assumptions": weeks[-1]["metrics"]["scenarios"]["assumptions"],
        "conclusion": (
            "Independent review needed. At least one exclusion improved all three weeks without lost coverage or higher drawdown."
            if any(r["review"] for r in results) else
            "Keep the book unchanged. No exclusion passed every sensitivity check."
        ),
        "limit": "Two discovery weeks and one follow-up. These simulations cannot authorize retirement.",
    }


def evidence(conn: sqlite3.Connection, proposal: sqlite3.Row, cache: dict[str, dict]) -> tuple[dict, list[dict]]:
    outcome, identity = portfolio._follow_up(conn, proposal, cache)
    if outcome != "persisted" or not identity:
        raise MissionError("The paper issue was not confirmed.")
    issue = portfolio._verify(conn, proposal, cache)
    weeks = [portfolio._load(conn, key, cache) for key in (proposal["prior_id"], proposal["current_id"], identity)]
    return issue, weeks


def source(
    conn: sqlite3.Connection, parent: sqlite3.Row, current: dict, cache: dict[str, dict], rule: str, scope: str,
) -> tuple[str, str, str, str]:
    """A historical result may justify a study only inside its original grant."""
    if (parent["mode"] != current["mode"] or parent["scope"] != "paper_gap"
            or parent["grant_id"] != current["grant_id"] or parent["policy_digest"] != current["digest"]
            or parent["state"] != "completed" or not parent["mission_id"]):
        raise MissionError("The local comparison requires a completed paper study under this grant.")
    mission = repo.get(conn, parent["mission_id"])
    proposal = portfolio._proposal_for(conn, mission)
    if (mission["state"] != "completed" or proposal["evidence_digest"] != parent["evidence_digest"]
            or proposal["id"] != parent["source_id"] or proposal["version"] != parent["source_version"] + 1):
        raise MissionError("The parent mission no longer matches the paper evidence.")
    issue, weeks = evidence(conn, proposal, cache)
    portfolio._check_current(conn, issue)
    if scope == "btc_range_gap":
        if issue["key"] != "gap:BTC:RANGE_BOUND":
            raise MissionError("The local study requires confirmed missing BTC range entries.")
    elif scope == "btc_overlap":
        parts = issue["key"].split(":")
        if (len(parts) != 3 or parts[0] != "overlap"
                or any(w["metrics"]["coverage"].get(sid, {}).get("market") != "BTC"
                       for w in weeks for sid in parts[1:])):
            raise MissionError("The fixed local study requires two overlapping BTC strategies.")
    else:
        raise MissionError("Unknown local study scope.")
    expiry = portfolio._day(weeks[-1]["end"], 2)
    digest = repo.digest([scope + "_v1", parent["id"], parent["evidence_digest"], weeks[-1]["id"], rule])
    return digest, parent["changed_at"], expiry, issue["title"]


def verify_link(conn: sqlite3.Connection, child: sqlite3.Row, cache: dict[str, dict]) -> str:
    """Verify the original evidence separately from today's permission to work."""
    from forven.research_missions import mandates

    parent = conn.execute(mandates.CURRENT + " AND d.id=?", (child["source_id"],)).fetchone()
    original = {"mode": child["mode"], "grant_id": child["grant_id"], "digest": child["policy_digest"]}
    if parent is None or source(conn, parent, original, cache, child["rule_digest"], child["scope"])[0] != child["evidence_digest"]:
        raise MissionError("The original paper evidence is unavailable.")
    return parent["mission_id"]


def verify_worker_input(conn: sqlite3.Connection, mission_id: str) -> None:
    """Rebuild all three paper windows in a read snapshot, outside the claim writer."""
    from forven.research_missions import mandates

    child = conn.execute(mandates.CURRENT + " AND x.mission_id=?", (mission_id,)).fetchone()
    try:
        if not child or child["scope"] not in ("btc_overlap", "btc_range_gap"):
            raise MissionError("No matching local study.")
        verify_link(conn, child, {})
    except MissionError as exc:
        raise Blocked("inputs_changed", "The original paper issue could not be verified.") from exc


@contextmanager
def verified_writer(mission_id: str) -> Iterator[sqlite3.Connection]:
    """Keep expensive verification outside the writer, fence it on that same connection."""
    from forven.research_missions import shadow_readiness

    with get_db() as conn:
        conn.execute("BEGIN")
        mission = repo.get(conn, mission_id)
        if mission["initiator"] != "operator" and mission["source"] == "local":
            revision = conn.execute("PRAGMA data_version").fetchone()[0]
            try:
                with portfolio._budget(30):
                    verify_worker_input(conn, mission_id)
                portfolio._begin_write(conn)
            except MissionError as exc:
                raise Blocked("inputs_changed", "Unable to confirm the original paper evidence.") from exc
            if (revision != conn.execute("PRAGMA data_version").fetchone()[0]
                    or shadow_readiness._credential_store_present(conn)):
                raise Blocked("inputs_changed", "Research inputs changed during verification. Recheck the paper study.")
        else:
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
        yield conn
