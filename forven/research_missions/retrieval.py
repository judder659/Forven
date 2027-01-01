"""Operator-only, preview-first history. No worker, model, publication or automatic guidance."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sqlite3
import time
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from forven.db import get_db, get_db_immediate
from forven.research_missions import (
    finding_comparison, finding_index, findings, policy, references, repository as repo, review_sources,
)
from forven.research_missions.models import MissionError, OPERATOR
from forven.work_budget import WorkDeadlineExceeded, check_work_budget, work_budget

_HOLD = "No reviewer has qualified for independent review in this pilot. Saved comparisons cannot guide agents."
_CHANGED = "The comparisons or their review changed. Check for new results again before saving."
_MISSING = "This version is unavailable. Recheck the original mission and preview current results."
_SEARCH_SECONDS = 8.0
_PUBLIC_FIELDS = (
    "id", "mission_id", "experiment_id", "revision", "version", "previous_id", "trusted",
    "subject", "source", "claim", "control", "scope", "conclusion", "summary", "limitations",
    "evidence_ids", "review_id", "review_version", "review_state", "holds", "measured_at",
)


class Scope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    mission_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    limit: int = Field(default=10, ge=1, le=20)


class Page(Scope):
    cursor: str | None = Field(default=None, pattern=r"^[1-9][0-9]{0,18}$")

    @field_validator("cursor")
    @classmethod
    def valid_cursor(cls, value: str | None) -> str | None:
        if value and int(value) > 2**63 - 1:
            raise ValueError("Invalid history page.")
        return value


class Cutoff(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    as_of: AwareDatetime | None = None

    @field_validator("as_of")
    @classmethod
    def valid_cutoff(cls, value: datetime | None) -> datetime | None:
        try:
            return value.astimezone(timezone.utc) if value else None
        except OverflowError as exc:
            raise ValueError("Invalid history cutoff.") from exc

    def until(self) -> str:
        now = policy.now()
        return min(now, self.as_of.isoformat(timespec="microseconds")) if self.as_of else now


class Search(Scope, Cutoff):
    # Use a visible entry's ID as the keyset, without revealing gaps between
    # authorized rows through an incrementing sequence number.
    cursor: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    subject: Literal["strategy", "setting"] | None = None
    conclusion: Literal["supported_in_scope", "contradicted", "inconclusive"] | None = None
    q: str = Field(default="", max_length=100)


class EmptyCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Correction(EmptyCommand):
    reason: Literal["measurement", "scope", "source"]


class SavePreview(Page):
    model_config = ConfigDict(strict=True)
    preview_digest: str = Field(pattern=r"^[a-f0-9]{64}$")


def _require_enabled() -> None:
    if reason := policy.history_disabled_reason():
        raise MissionError(reason, 503)


def _version(projection: dict, version: int, previous: str | None) -> dict:
    # Store identities and references only. Re-rendering the same receipts with
    # different wording must not make a link stale or manufacture a new study.
    body = {**projection, "version": version, "previous_id": previous, "trusted": False}
    identity = {key: body[key] for key in (
        "experiment_id", "mission_id", "revision", "version", "previous_id", "review_id", "review_version",
        "measured_at", "evidence_ids", "evidence_digest",
    )}
    return {**body, "id": repo.digest(identity)}


def _public(body: dict) -> dict:
    return {key: body[key] for key in _PUBLIC_FIELDS}


def _matches(conn: sqlite3.Connection, row: sqlite3.Row, item: dict) -> bool:
    links = [tuple(r) for r in conn.execute(
        "SELECT ordinal,evidence_id FROM research_finding_evidence WHERE finding_id=? ORDER BY ordinal", (row["id"],),
    )]
    return (row["visibility"] == "operator_history" and links == list(enumerate(item["evidence_ids"]))
            and all(row[k] == item[k] for k in (
                "id", "experiment_id", "version", "previous_id", "evidence_digest",
                "review_id", "review_version", "measured_at",
            )))


def _latest(conn: sqlite3.Connection, experiment_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM research_findings WHERE experiment_id=? ORDER BY version DESC LIMIT 1",
        (experiment_id,),
    ).fetchone()


def _draft(conn: sqlite3.Connection, projection: dict) -> dict | None:
    prior = _latest(conn, projection["experiment_id"])
    if prior is None:
        return _version(projection, 1, None)
    # A broken restore cannot become a valid chain by appending a fresh review.
    if not _versions(conn, {**projection, "id": prior["id"]}, policy.now()):
        raise findings.Unavailable()
    if prior["evidence_digest"] == projection["evidence_digest"]:
        if not _matches(conn, prior, _version(projection, prior["version"], prior["previous_id"])):
            raise findings.Unavailable()
        return None
    # A restored or incomplete event log must not roll a review back.
    if prior["review_version"] > projection["review_version"]:
        raise findings.Unavailable()
    return _version(projection, prior["version"] + 1, prior["id"])


def _page(
    conn: sqlite3.Connection, page: Page, *, checked: dict[str, review_sources.CheckedSource] | None = None,
) -> tuple[dict, dict[str, review_sources.CheckedSource]]:
    """Bind one operator preview to the current source page and every proposed version.

    On the reader, check permitted local inputs before the write transaction.
    On the writer, require the same identities and reuse only their checked stamps.
    """
    _require_enabled()
    rows = conn.execute("""
        SELECT e.*,m.sequence AS position FROM research_missions m
        JOIN research_studies s ON s.mission_id=m.id AND s.subject IN ('strategy','setting')
        JOIN research_experiments e ON e.mission_id=m.id
        JOIN research_assessments a ON a.experiment_id=e.id
        WHERE m.owner=? AND m.origin='operator' AND e.state='closed'
          AND e.revision=(SELECT MAX(revision) FROM research_experiments WHERE mission_id=m.id)
          AND (? IS NULL OR m.id=?) AND (? IS NULL OR m.sequence<?)
        ORDER BY m.sequence DESC LIMIT ?
    """, (OPERATOR, page.mission_id, page.mission_id, page.cursor, page.cursor, page.limit + 1)).fetchall()
    sources: dict[str, review_sources.CheckedSource] = {}
    items = []
    unchanged = unavailable = 0
    for exp in rows[:page.limit]:
        key = exp["id"]
        # Never attempt to load an unverified / new source under the writer.
        if checked is not None and key not in checked:
            unavailable += 1
            continue
        try:
            projection, sources[key] = findings.verify_source(conn, exp, source=checked[key] if checked else None)
            item = _draft(conn, projection)
        except findings.Unavailable:
            unavailable += 1
        else:
            if item is None:
                unchanged += 1
            else:
                items.append(item)
    cursor = str(rows[page.limit - 1]["position"]) if len(rows) > page.limit else None
    _require_enabled()
    digest = repo.digest([page.model_dump(), [r["id"] for r in rows[:page.limit]], items, unchanged, unavailable, cursor])
    return {
        "items": items, "preview_digest": digest, "next_cursor": cursor,
        "unchanged": unchanged, "unavailable": unavailable,
    }, sources


def preview(page: Page) -> dict:
    _require_enabled()
    with get_db() as conn:
        conn.execute("BEGIN")
        result, sources = _page(conn, page)
        _check_files(conn, list(sources.items()))
    return {**result, "items": [_public(item) for item in result["items"]]}


def _receipt(conn: sqlite3.Connection, digest: str, scope: str) -> dict | None:
    row = conn.execute(
        "SELECT saved FROM research_finding_imports WHERE preview_digest=? AND scope_digest=?", (digest, scope),
    ).fetchone()
    # A replay acknowledges the count only. It never returns a previously visible summary.
    return {"saved": row["saved"]} if row else None


def _insert(conn: sqlite3.Connection, digest: str, item: dict) -> None:
    inserted = conn.execute("""
        INSERT INTO research_findings(id,experiment_id,version,previous_id,visibility,review_id,review_version,
                                      evidence_digest,measured_at,preview_digest)
        VALUES(:id,:experiment_id,:version,:previous_id,'operator_history',:review_id,:review_version,
               :evidence_digest,:measured_at,:preview_digest)
    """, {**item, "preview_digest": digest})
    conn.executemany(
        "INSERT INTO research_finding_evidence(finding_id,ordinal,evidence_id) VALUES(?,?,?)",
        [(item["id"], index, evidence_id) for index, evidence_id in enumerate(item["evidence_ids"])],
    )
    finding_index.add(conn, inserted.lastrowid, _public(item))


def save(command: SavePreview) -> dict:
    """A stale preview writes nothing. A lost response can be retried without duplicating a version."""
    _require_enabled()
    page = Page(**command.model_dump(exclude={"preview_digest"}))
    digest, scope = command.preview_digest, repo.digest(page.model_dump())
    with get_db() as conn:
        conn.execute("BEGIN")
        if receipt := _receipt(conn, digest, scope):
            return receipt
        result, sources = _page(conn, page)
    with get_db_immediate() as conn:
        _require_enabled()
        if receipt := _receipt(conn, digest, scope):
            return receipt
        if not result["items"] or result["preview_digest"] != digest:
            raise MissionError(_CHANGED)
        confirmed, checked = _page(conn, page, checked=sources)
        if confirmed["preview_digest"] != digest:
            raise MissionError(_CHANGED)
        saved = len(confirmed["items"])
        conn.execute(
            "INSERT INTO research_finding_imports(preview_digest,scope_digest,saved,created_at) VALUES(?,?,?,?)",
            (digest, scope, saved, policy.now()),
        )
        for item in confirmed["items"]:
            _insert(conn, digest, item)
        # The first local file can change while a later study or its index
        # entry is being checked. Roll back this entire page in that case.
        _check_files(conn, list(checked.items()))
        _require_enabled()
        return {"saved": saved}


def _valid_dates(row: sqlite3.Row) -> bool:
    try:
        saved = datetime.fromisoformat(row["saved_at"]).astimezone(timezone.utc)
        if saved.isoformat(timespec="microseconds") != row["saved_at"]:
            return False
        if row["flagged_at"] is not None or row["correction_reason"] is not None:
            Correction(reason=row["correction_reason"])
            flagged = datetime.fromisoformat(row["flagged_at"]).astimezone(timezone.utc)
            if (flagged.isoformat(timespec="microseconds") != row["flagged_at"]
                    or not row["saved_at"] <= row["flagged_at"] <= policy.now()):
                return False
    except (ValueError, TypeError, OverflowError):
        return False
    return True


def _verified(
    conn: sqlite3.Connection, row: sqlite3.Row, source: review_sources.CheckedSource | None = None,
    trail: list[dict] | None = None,
) -> tuple[dict, review_sources.CheckedSource] | None:
    if not _valid_dates(row):
        return None
    exp = conn.execute(
        "SELECT * FROM research_experiments WHERE id=?", (row["experiment_id"],),
    ).fetchone()
    if not exp:
        return None
    try:
        projection, stamp = findings.verify_source(conn, exp, source=source)
    except findings.Unavailable:
        return None
    item = _version(projection, row["version"], row["previous_id"])
    if not _matches(conn, row, item):
        return None
    versions = _versions(conn, item, row["display_until"])
    if not versions:
        return None
    if trail is not None:
        trail.extend(versions)
    result = _public(item)
    # Keep each current concern visible to eligibility checks in SQL. Only
    # the historical display projection omits later correction requests.
    if row["correction_reason"] is not None and row["flagged_at"] <= row["display_until"]:
        result["correction_reason"] = row["correction_reason"]
    return result, stamp


def _current(
    conn: sqlite3.Connection, row: sqlite3.Row | None,
) -> tuple[dict, review_sources.CheckedSource] | None:
    return _verified(conn, row) if row else None


# Use the profile and source tables as authority even for direct links.
# Apply the time limit to a current version. Never resurrect a superseded
# version by searching for a date before its correction.
_VISIBLE = """
    SELECT f.*,i.created_at AS saved_at,c.reason AS correction_reason,c.created_at AS flagged_at,
           :until AS display_until
    FROM research_findings f
    LEFT JOIN research_finding_corrections c ON c.finding_id=f.id
    JOIN research_finding_imports i ON i.preview_digest=f.preview_digest
    JOIN research_experiments e ON e.id=f.experiment_id
    JOIN research_missions m ON m.id=e.mission_id
    JOIN research_studies s ON s.mission_id=m.id
    WHERE m.owner=:owner AND m.origin='operator' AND s.subject IN ('strategy','setting')
      AND f.visibility='operator_history' AND i.created_at<=:until AND f.measured_at<=i.created_at
      AND NOT EXISTS (SELECT 1 FROM research_findings n
                      WHERE n.experiment_id=f.experiment_id AND n.version>f.version)
"""


def _lookup(
    conn: sqlite3.Connection, finding_id: str, until: str, source: review_sources.CheckedSource | None = None,
    *, trail: list[dict] | None = None,
) -> tuple[dict, review_sources.CheckedSource]:
    row = conn.execute(_VISIBLE + " AND f.id=:id", {
        "owner": OPERATOR, "id": finding_id, "until": until,
    }).fetchone()
    if row and (checked := _verified(conn, row, source, trail)):
        return checked
    raise MissionError(_MISSING, 404)


def detail(finding_id: str, cutoff: Cutoff = Cutoff()) -> dict:
    _require_enabled()
    with get_db() as conn:
        conn.execute("BEGIN")
        item, _ = _lookup(conn, finding_id, cutoff.until())
        _require_enabled()
        return item


@contextmanager
def _bounded(action: str = "search") -> Iterator[None]:
    """Never turn incomplete verification into an empty or partial result."""
    try:
        with work_budget(time.monotonic() + _SEARCH_SECONDS):
            yield
            check_work_budget()
            _require_enabled()
    except WorkDeadlineExceeded as exc:
        remedy = "Narrow the search to one mission." if action == "search" else f"Retry the {action} later."
        raise MissionError(f"History verification timed out. {remedy}", 408) from exc


def _study(conn: sqlite3.Connection, item: dict) -> tuple[dict, dict]:
    # Only read a plan after full verification in this same snapshot. It is
    # needed to compare inputs and costs but is never part of the public view.
    plan, = conn.execute(
        "SELECT plan_json FROM research_experiments WHERE id=?", (item["experiment_id"],),
    ).fetchone()
    return item, json.loads(plan)


def _check_files(conn: sqlite3.Connection, sources: list[tuple[str, review_sources.CheckedSource]]) -> None:
    # The SQLite transaction cannot freeze local market files across a scan.
    for experiment_id, source in sources:
        if source.stamp:
            check_work_budget()
            exp = conn.execute("SELECT * FROM research_experiments WHERE id=?", (experiment_id,)).fetchone()
            if not exp or source.issue(conn, exp):
                raise MissionError("The source changed. Refresh history and retry.")


def _versions(conn: sqlite3.Connection, anchor: dict, until: str) -> list[dict]:
    """Audit import identities only after rechecking the current source.

    Old reports and former review text cannot be reauthorized by an old link.
    Confirm the chain, measurements and review event count before showing even
    a superseded version's ID, saved time or correction category.
    """
    versions: list[dict] = []
    previous = None
    lower_bound = anchor["measured_at"]
    # review_state._version is one plus the number of durable events.
    # A clock tick can contain both the import and the next review event.
    # Their sequence and recorded revision disambiguate the two boundaries.
    events: list[tuple[str, str]] = []
    for event in conn.execute("""
        SELECT r.id,e.created_at,r.created_at AS requested_at FROM research_reviews r
        JOIN research_events e ON e.mission_id=r.mission_id
        WHERE r.experiment_id=? ORDER BY e.sequence
    """, (anchor["experiment_id"],)):
        check_work_budget()
        # Billing receipts can omit the fraction on a whole second.
        requested = references.utc_time(event["requested_at"])
        at = references.utc_time(event["created_at"])
        if not requested or not at or at < requested or requested.isoformat(timespec="microseconds") < lower_bound:
            return []
        stamp = at.isoformat(timespec="microseconds")
        if events and events[-1][1] > stamp:
            return []
        events.append((event["id"], stamp))
    rows = conn.execute("""
        SELECT f.*,i.created_at AS saved_at,c.reason AS correction_reason,c.created_at AS flagged_at
        FROM research_findings f JOIN research_finding_imports i ON i.preview_digest=f.preview_digest
        LEFT JOIN research_finding_corrections c ON c.finding_id=f.id
        WHERE f.experiment_id=? ORDER BY f.version
    """, (anchor["experiment_id"],))
    for number, row in enumerate(rows, start=1):
        check_work_budget()
        identity = _version({
            **anchor, "review_id": row["review_id"], "review_version": row["review_version"],
            "evidence_digest": row["evidence_digest"],
        }, number, previous)
        revision = row["review_version"]
        if (not _valid_dates(row) or not lower_bound <= row["saved_at"] <= until
                or type(revision) is not int or not 1 <= revision <= len(events) + 1
                or (versions and revision < versions[-1]["review_version"])
                or not _matches(conn, row, identity)):
            return []
        count = revision - 1
        if (row["review_id"] != (events[count - 1][0] if count else None)
                or (count and events[count - 1][1] > row["saved_at"])
                or (count < len(events) and events[count][1] < row["saved_at"])):
            return []
        entry = {
            "id": row["id"], "version": number, "saved_at": row["saved_at"], "supersedes": previous,
            "review_version": row["review_version"],
            "refines": previous if versions and row["review_version"] > versions[-1]["review_version"] else None,
            "correction_reason": row["correction_reason"] if row["flagged_at"] and row["flagged_at"] <= until else None,
        }
        versions.append(entry)
        previous, lower_bound = row["id"], row["saved_at"]
    return versions if previous == anchor["id"] else []


def _provenance(conn: sqlite3.Connection, anchor: dict, plan: dict, versions: list[dict]) -> dict:
    frozen, = conn.execute(
        "SELECT frozen_at FROM research_experiments WHERE id=?", (anchor["experiment_id"],),
    ).fetchone()
    declaration = plan["declaration"]
    if anchor["subject"] == "setting":
        conditions = [plan["simulation"], plan["quality"], plan["primary"]]
        question = "Would the result hold on a new workload with different worker availability?"
    else:
        conditions = [
            f"The selection sample ran from {plan['start']} through {plan['end']}. "
            f"The later period began at {plan['later_start']}.",
            declaration["tradeoffs"],
        ]
        question = "Would the result persist in a different market sample at the same costs?"
    return {
        "versions": versions, "author": declaration["author"], "declared_at": frozen,
        "metric": declaration["primary_outcome"], "sample": declaration["sample"], "conditions": conditions,
        "alternative": declaration["alternative"], "question": question,
    }


def has_correction(conn: sqlite3.Connection, experiment_id: str) -> bool:
    """All review versions of an experiment cite the same immutable measurements.

    A newer critique cannot resolve a concern. Preserve the original flag in
    history, but withhold the whole experiment from reuse while unresolved.
    """
    return conn.execute("""
        SELECT 1 FROM research_findings f JOIN research_finding_corrections c ON c.finding_id=f.id
        WHERE f.experiment_id=? LIMIT 1
    """, (experiment_id,)).fetchone() is not None


def prior_evidence(mission_id: str, experiment_id: str) -> dict:
    """Read saved comparisons whose measurements were already in the frozen declaration."""
    _require_enabled()
    with _bounded("prior evidence lookup"), get_db() as conn:
        conn.execute("BEGIN")
        exp = conn.execute("""
            SELECT e.* FROM research_experiments e JOIN research_missions m ON m.id=e.mission_id
            JOIN research_studies s ON s.mission_id=m.id
            WHERE m.owner=? AND m.origin='operator' AND m.id=? AND e.id=? AND e.state='closed'
              AND s.subject IN ('strategy','setting')
        """, (OPERATOR, mission_id, experiment_id)).fetchone()
        if not exp:
            raise MissionError(_MISSING, 404)
        try:
            anchor, stamp = findings.verify_source(conn, exp)
        except findings.Unavailable:
            raise MissionError(_MISSING, 404) from None
        sources = [(experiment_id, stamp)]
        plan = json.loads(exp["plan_json"])
        declared = set(plan["prior_evidence_ids"])
        # A result imported after the freeze cannot retroactively become a
        # prior finding. Never revive an old version or include a disputed one.
        rows = conn.execute(_VISIBLE + """
            AND m.id<>:mission AND s.subject=:subject AND c.finding_id IS NULL
            ORDER BY f.measured_at DESC,m.sequence DESC
        """, {
            "owner": OPERATOR, "until": exp["frozen_at"], "subject": anchor["subject"], "mission": mission_id,
        })
        studies: list[tuple[dict, dict]] = []
        for row in rows:
            check_work_budget()
            if not declared:
                break
            if has_correction(conn, row["experiment_id"]):
                continue
            verified = _verified(conn, row)
            if not verified:
                continue
            item, source = verified
            if not set(item["evidence_ids"]) <= declared:
                continue
            _, candidate = _study(conn, item)
            if finding_comparison._scope_difference(anchor["subject"], plan, candidate):
                continue
            sources.append((item["experiment_id"], source))
            studies.append((item, candidate))
        result = finding_comparison.compare((anchor, plan), studies)
        _check_files(conn, sources)
        return {
            "mission_id": mission_id, "experiment_id": experiment_id, "as_of": exp["frozen_at"],
            "study_count": len(studies), "input_count": len({study["data_digest"] for _, study in studies}),
            "related": result["related"],
        }


def comparison(finding_id: str, cutoff: Cutoff = Cutoff()) -> dict:
    """Compare across missions, regardless of the list's text and conclusion filters."""
    _require_enabled()
    with _bounded("comparison"), get_db() as conn:
        conn.execute("BEGIN")
        until = cutoff.until()
        trail: list[dict] = []
        anchor, stamp = _lookup(conn, finding_id, until, trail=trail)
        sources = [(anchor["experiment_id"], stamp)]
        rows = conn.execute(_VISIBLE + """
            AND s.subject=:subject AND f.id<>:id ORDER BY f.measured_at DESC,m.sequence DESC
        """, {"owner": OPERATOR, "until": until, "subject": anchor["subject"], "id": finding_id})
        studies = []
        for row in rows:
            check_work_budget()
            if verified := _verified(conn, row):
                item, stamp = verified
                sources.append((item["experiment_id"], stamp))
                studies.append(_study(conn, item))
        selected = _study(conn, anchor)
        result = finding_comparison.compare(selected, studies)
        provenance = _provenance(conn, anchor, selected[1], trail)
        _check_files(conn, sources)
        return {"anchor": anchor, "provenance": provenance, **result}


def flag(finding_id: str, command: Correction) -> dict:
    """One operator concern per exact version. No task, progression or source edit."""
    _require_enabled()
    with get_db() as conn:
        conn.execute("BEGIN")
        _, stamp = _lookup(conn, finding_id, policy.now())
    with get_db_immediate() as conn:
        _require_enabled()
        item, _ = _lookup(conn, finding_id, policy.now(), stamp)
        if prior := item.get("correction_reason"):
            if prior != command.reason:
                raise MissionError("This version was already flagged. Refresh history.")
        else:
            conn.execute(
                "INSERT INTO research_finding_corrections(finding_id,reason,created_at) VALUES(?,?,?)",
                (finding_id, command.reason, policy.now()),
            )
        _require_enabled()
        return {"reason": command.reason}


def rebuild() -> dict:
    """Rebuild from current evidence. Keep slow file access outside the writer."""
    _require_enabled()
    with get_db() as conn, _bounded("index rebuild"):
        conn.execute("BEGIN")
        version = conn.execute("PRAGMA data_version").fetchone()[0]
        rows = conn.execute(_VISIBLE, {"owner": OPERATOR, "until": policy.now()})
        entries = []
        local = []
        for row in rows:
            check_work_budget()
            if verified := _verified(conn, row):
                item, source = verified
                entries.append((row["sequence"], item))
                if source.stamp:
                    local.append((item["experiment_id"], source))
        # data_version is meaningful only on the same connection. Refuse a
        # stale rebuild if any other transaction committed while we checked.
        conn.commit()
        check_work_budget()
        conn.execute("PRAGMA busy_timeout=1000")
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise MissionError("The profile is busy. Retry the rebuild.") from exc
        _require_enabled()
        if version != conn.execute("PRAGMA data_version").fetchone()[0]:
            raise MissionError(_CHANGED)
        with work_budget(time.monotonic() + 1.0):
            _check_files(conn, local)
            available = finding_index.rebuild(conn, entries)
            check_work_budget()
        return {"indexed": len(entries) if available else 0, "available": available}


def _search_page(conn: sqlite3.Connection, query: Search) -> tuple[list[dict], str | None]:
    check_work_budget()
    until = query.until()
    phrase = query.q.strip().casefold()
    matches = finding_index.matches(conn, phrase) if phrase else None
    args = {
        "owner": OPERATOR, "until": until, "subject": query.subject, "conclusion": query.conclusion,
        "mission": query.mission_id, "cursor": query.cursor,
    }
    visible = _VISIBLE + """
        AND (:mission IS NULL OR m.id=:mission)
        AND (:subject IS NULL OR s.subject=:subject)
        AND (:conclusion IS NULL OR e.conclusion=:conclusion)
    """
    sources = []

    def match(row: sqlite3.Row | None) -> dict | None:
        checked = _current(conn, row)
        check_work_budget()
        if not checked:
            return None
        item, source = checked
        if matches and not matches(row, item):
            return None
        if source.stamp:
            sources.append((item["experiment_id"], source))
        return item

    if query.cursor:
        # A saved ID must not remain a usable cursor after its access is withdrawn.
        row = conn.execute(visible + " AND f.id=:cursor", args).fetchone()
        if not match(row):
            raise MissionError("This history page has changed. Restart the search.")
        args["before"] = row["sequence"]
        visible += " AND f.sequence<:before"
    items = []
    next_cursor = None
    for row in conn.execute(visible + " ORDER BY f.sequence DESC", args):
        check_work_budget()
        if item := match(row):
            if len(items) == query.limit:
                next_cursor = items[-1]["id"]
                break
            items.append(item)
    # Include the cursor and lookahead because both affect the page boundary.
    _check_files(conn, sources)
    return items, next_cursor


def search(query: Search) -> dict:
    """Only verified, authorized results contribute to matches or to the next cursor."""
    from forven.research_missions import portfolio

    reason = policy.history_disabled_reason()
    result = {
        "portfolio_enabled": portfolio.enabled(),
        "enabled": reason is None, "disabled_reason": reason,
        "publication_hold": _HOLD, "items": [], "next_cursor": None,
    }
    if reason:
        return result
    with _bounded(), get_db() as conn:
        conn.execute("BEGIN")
        result["items"], result["next_cursor"] = _search_page(conn, query)
    return result
