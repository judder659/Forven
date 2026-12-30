"""Operator-only, preview-first history. No worker, model, publication or automatic guidance."""

from __future__ import annotations

from datetime import datetime, timezone
import sqlite3
import time
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from forven.db import get_db, get_db_immediate
from forven.research_missions import findings, policy, repository as repo, review_sources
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


class Search(Scope):
    # Use a visible entry's ID as the keyset, without revealing gaps between
    # authorized rows through an incrementing sequence number.
    cursor: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    subject: Literal["strategy", "setting"] | None = None
    conclusion: Literal["supported_in_scope", "contradicted", "inconclusive"] | None = None
    q: str = Field(default="", max_length=100)
    as_of: AwareDatetime | None = None

    @field_validator("as_of")
    @classmethod
    def valid_cutoff(cls, value: datetime | None) -> datetime | None:
        try:
            return value.astimezone(timezone.utc) if value else None
        except OverflowError as exc:
            raise ValueError("Invalid history cutoff.") from exc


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
                "id", "experiment_id", "evidence_digest", "review_id", "review_version", "measured_at",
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
        result, _ = _page(conn, page)
    return {**result, "items": [_public(item) for item in result["items"]]}


def _receipt(conn: sqlite3.Connection, digest: str, scope: str) -> dict | None:
    row = conn.execute(
        "SELECT saved FROM research_finding_imports WHERE preview_digest=? AND scope_digest=?", (digest, scope),
    ).fetchone()
    # A replay acknowledges the count only. It never returns a previously visible summary.
    return {"saved": row["saved"]} if row else None


def _insert(conn: sqlite3.Connection, digest: str, item: dict) -> None:
    conn.execute("""
        INSERT INTO research_findings(id,experiment_id,version,previous_id,visibility,review_id,review_version,
                                      evidence_digest,measured_at,preview_digest)
        VALUES(:id,:experiment_id,:version,:previous_id,'operator_history',:review_id,:review_version,
               :evidence_digest,:measured_at,:preview_digest)
    """, {**item, "preview_digest": digest})
    conn.executemany(
        "INSERT INTO research_finding_evidence(finding_id,ordinal,evidence_id) VALUES(?,?,?)",
        [(item["id"], index, evidence_id) for index, evidence_id in enumerate(item["evidence_ids"])],
    )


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
        confirmed, _ = _page(conn, page, checked=sources)
        if confirmed["preview_digest"] != digest:
            raise MissionError(_CHANGED)
        saved = len(confirmed["items"])
        conn.execute(
            "INSERT INTO research_finding_imports(preview_digest,scope_digest,saved,created_at) VALUES(?,?,?,?)",
            (digest, scope, saved, policy.now()),
        )
        for item in confirmed["items"]:
            _insert(conn, digest, item)
        _require_enabled()
        return {"saved": saved}


def _current(conn: sqlite3.Connection, row: sqlite3.Row) -> dict | None:
    try:
        saved = datetime.fromisoformat(row["saved_at"]).astimezone(timezone.utc)
        if saved.isoformat(timespec="microseconds") != row["saved_at"]:
            return None
    except (ValueError, TypeError, OverflowError):
        return None
    exp = conn.execute(
        "SELECT * FROM research_experiments WHERE id=?", (row["experiment_id"],),
    ).fetchone()
    if not exp:
        return None
    try:
        projection = findings.project(conn, exp)
    except findings.Unavailable:
        return None
    item = _version(projection, row["version"], row["previous_id"])
    return _public(item) if _matches(conn, row, item) else None


# Use the profile and source tables as authority even for direct links.
# Apply the time limit to a current version. Never resurrect a superseded
# version by searching for a date before its correction.
_VISIBLE = """
    SELECT f.*,i.created_at AS saved_at FROM research_findings f
    JOIN research_finding_imports i ON i.preview_digest=f.preview_digest
    JOIN research_experiments e ON e.id=f.experiment_id
    JOIN research_missions m ON m.id=e.mission_id
    JOIN research_studies s ON s.mission_id=m.id
    WHERE m.owner=:owner AND m.origin='operator' AND s.subject IN ('strategy','setting')
      AND f.visibility='operator_history' AND i.created_at<=:until AND f.measured_at<=i.created_at
      AND NOT EXISTS (SELECT 1 FROM research_findings n
                      WHERE n.experiment_id=f.experiment_id AND n.version>f.version)
"""


def detail(finding_id: str) -> dict:
    _require_enabled()
    with get_db() as conn:
        conn.execute("BEGIN")
        row = conn.execute(_VISIBLE + " AND f.id=:id", {
            "owner": OPERATOR, "id": finding_id, "until": policy.now(),
        }).fetchone()
        if row and (item := _current(conn, row)):
            _require_enabled()
            return item
    raise MissionError(_MISSING, 404)


def _contains(item: dict, phrase: str) -> bool:
    text = (
        item["claim"], item["control"], item["scope"], item["summary"], item["subject"], item["source"],
        item["conclusion"].replace("_", " "), *item["limitations"], *item["holds"],
    )
    return any(phrase in field.casefold() for field in text)


def _search_page(conn: sqlite3.Connection, query: Search) -> tuple[list[dict], str | None]:
    check_work_budget()
    until = policy.now()
    if query.as_of:
        until = min(until, query.as_of.isoformat(timespec="microseconds"))
    phrase = query.q.strip().casefold()
    args = {
        "owner": OPERATOR, "until": until, "subject": query.subject, "conclusion": query.conclusion,
        "mission": query.mission_id, "cursor": query.cursor,
    }
    visible = _VISIBLE + """
        AND (:mission IS NULL OR m.id=:mission)
        AND (:subject IS NULL OR s.subject=:subject)
        AND (:conclusion IS NULL OR e.conclusion=:conclusion)
    """
    if query.cursor:
        # A saved ID must not remain a usable cursor after its access is withdrawn.
        row = conn.execute(visible + " AND f.id=:cursor", args).fetchone()
        anchor = _current(conn, row) if row else None
        check_work_budget()
        if not anchor or (phrase and not _contains(anchor, phrase)):
            raise MissionError("This history page has changed. Restart the search.")
        args["before"] = row["sequence"]
        visible += " AND f.sequence<:before"
    items = []
    for row in conn.execute(visible + " ORDER BY f.sequence DESC", args):
        check_work_budget()
        item = _current(conn, row)
        check_work_budget()
        if not item or (phrase and not _contains(item, phrase)):
            continue
        if len(items) == query.limit:
            return items, items[-1]["id"]
        items.append(item)
    return items, None


def search(query: Search) -> dict:
    """Only verified, authorized results contribute to matches or to the next cursor."""
    reason = policy.history_disabled_reason()
    result = {
        "enabled": reason is None, "disabled_reason": reason,
        "publication_hold": _HOLD, "items": [], "next_cursor": None,
    }
    if reason:
        return result
    # An unsuccessful text search can otherwise revalidate the whole profile
    # under one snapshot. Never return a timeout as an empty or partial result.
    try:
        with work_budget(time.monotonic() + _SEARCH_SECONDS), get_db() as conn:
            conn.execute("BEGIN")
            result["items"], result["next_cursor"] = _search_page(conn, query)
            check_work_budget()
            _require_enabled()
    except WorkDeadlineExceeded as exc:
        raise MissionError("History verification timed out. Narrow the search to one mission.", 408) from exc
    return result
