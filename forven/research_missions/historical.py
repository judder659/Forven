"""Reference-only historical imports. Never convert a legacy outcome into a prediction."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
import re
import sqlite3

from pydantic import Field

from forven.db import get_db, kv_read_scope
from forven.research_contract import get_effective_research_settings
from forven.research_holdout import protected_cutoff
from forven.research_missions import policy, references, repository as repo, retrieval
from forven.research_missions.historical_schema import install_schema as install_schema
from forven.research_missions.models import MissionError
from forven.work_budget import check_work_budget

_CHANGED = "These historical references changed. Start a new preview."


class Query(retrieval.Cutoff):
    cursor: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    limit: int = Field(default=10, ge=1, le=20, strict=True)


class Save(Query):
    preview_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def _date_bound(value: str | None, *, end: bool = False) -> datetime | None:
    # Legacy date-only backtests may cover the entire closing UTC day.
    if value and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        value += "T23:59:59.999999Z" if end else "T00:00:00Z"
    return references.utc_time(value)


def _artifacts(
    conn: sqlite3.Connection, hypothesis: sqlite3.Row, allowed: frozenset[str], until: datetime,
) -> list[sqlite3.Row] | None:
    # Do not infer that a missing or disabled benchmarking source was an internal idea.
    records = conn.execute(
        """SELECT id,source_type,created_at,cached_at,cached_content_hash,source_ref FROM hypothesis_artifacts
           WHERE hypothesis_id=? ORDER BY id LIMIT 33""", (hypothesis["id"],),
    ).fetchall()
    if hypothesis["lane"] != "benchmarking":
        return [] if not records and hypothesis["source_type"] in references.INTERNAL else None
    if not 1 <= len(records) <= 32 or not references.benchmark_origin(hypothesis["source_type"], allowed):
        return None
    for row in records:
        if any(value is not None and not isinstance(value, str) for value in row):
            return None
        if not references.artifact_time(row, allowed, until):
            return None
    return records


# Both stored halves must describe a completed ordinary job. Keep legacy
# records without status, but never let a config override a failed result.
# Only the two constant column names below are substituted into this SQL.
_FINISHED = """
    CASE WHEN json_valid({blob}) THEN
        json_type({blob})='object'
        AND lower(trim(COALESCE(json_extract({blob},'$.status'),'completed'))) IN ('completed','done','succeeded')
        AND trim(COALESCE(json_extract({blob},'$.error'),''))=''
        AND COALESCE(json_extract({blob},'$.what_if'),0)=0
        AND COALESCE(json_extract({blob},'$.offline_example'),0)=0
        AND COALESCE(json_extract({blob},'$.holdout'),0)=0
        AND COALESCE(json_extract({blob},'$.holdout_spent'),0)=0
        AND COALESCE(json_extract({blob},'$.timeframe'),b.timeframe)=b.timeframe
    END
"""


def _results(
    conn: sqlite3.Connection, hypothesis: sqlite3.Row, created: datetime, until: datetime, seal: datetime | None,
) -> Iterator[tuple[dict, str | None]]:
    # Select association and window headers only. Keep scores and error text private.
    rows = conn.execute(f"""
        SELECT b.result_id,b.strategy_id,b.start_date,b.end_date,b.created_at,b.timeframe,
               s.created_at AS registered_at,
               json_extract(b.config_json,'$.strategy_id') AS declared_strategy,
               json_extract(b.config_json,'$.hypothesis_id') AS declared_hypothesis,
               json_extract(b.config_json,'$.start') AS config_start,
               json_extract(b.config_json,'$.start_date') AS config_start_date,
               json_extract(b.metrics_json,'$.start') AS metrics_start,
               json_extract(b.metrics_json,'$.start_date') AS metrics_start_date,
               json_extract(b.config_json,'$.end') AS config_end,
               json_extract(b.config_json,'$.end_date') AS config_end_date,
               json_extract(b.metrics_json,'$.end') AS metrics_end,
               json_extract(b.metrics_json,'$.end_date') AS metrics_end_date
        FROM strategies s JOIN backtest_results b ON b.strategy_id=s.id
        WHERE s.hypothesis_id=? AND b.result_type='backtest' AND b.deleted_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM backtest_result_trash WHERE result_id=b.result_id)
          AND {_FINISHED.format(blob="b.config_json")}
          AND {_FINISHED.format(blob="b.metrics_json")}
        ORDER BY b.result_id
    """, (hypothesis["id"],))
    for row in rows:
        check_work_budget()
        # SQLite legacy files can contain non-text headers despite their
        # declared affinity. Do not let a malformed record abort a whole page.
        if any(value is not None and not isinstance(value, str) for value in row):
            continue
        start = _date_bound(row["start_date"])
        end = _date_bound(row["end_date"], end=True)
        saved = references.utc_time(row["created_at"])
        duration = re.fullmatch(r"([1-9][0-9]{0,3})([mhdw])", row["timeframe"] or "")
        if not row["result_id"] or not start or not end or not saved or not duration or not start <= end <= saved <= until:
            continue
        # Verify all competing bounds before accepting the window. Leave the
        # pointer identity unchanged for earlier imports with matching headers.
        starts = ("config_start", "config_start_date", "metrics_start", "metrics_start_date")
        ends = ("config_end", "config_end_date", "metrics_end", "metrics_end_date")
        if any(row[k] is not None and _date_bound(row[k]) != start for k in starts):
            continue
        if any(row[k] is not None and _date_bound(row[k], end=True) != end for k in ends):
            continue
        identity = {key: row[key] for key in row.keys() if key not in starts + ends}
        minutes = int(duration[1]) * {"m": 1, "h": 60, "d": 1440, "w": 10080}[duration[2]]
        # A date-only end might name the day of the final bar's open.
        # Conservatively allow that open as late as the last instant of the day.
        span = timedelta(minutes=minutes)
        if min(saved, seal or saved) - end < span:
            continue
        registered = references.utc_time(row["registered_at"])
        issue = None
        if not registered or not created <= registered <= saved:
            issue = "registration_time"
        elif row["declared_strategy"] != row["strategy_id"] or row["declared_hypothesis"] not in (None, hypothesis["id"]):
            issue = "registration_link"
        yield identity, issue


def _references(conn: sqlite3.Connection, until: datetime) -> Iterator[dict]:
    try:
        with kv_read_scope(connection=conn):
            settings = get_effective_research_settings()
        # Never use an ambient unsealing override. A past filter cannot reopen a
        # date now protected or include work in that filter's protected period.
        if not isinstance(settings.get("research_holdout"), dict):
            raise ValueError("Unreadable policy")
        cutoffs = [protected_cutoff(settings["research_holdout"], now=t) for t in (None, until)]
        seal = min((cut.to_pydatetime() for cut in cutoffs if cut is not None), default=None)
        allowed = references.allowed_sources(settings)
    except (ValueError, TypeError, AttributeError, OverflowError, KeyError) as exc:
        raise MissionError("Historical research permissions are unavailable.", 503) from exc
    rows = conn.execute("""
        SELECT id,display_id,created_at,lane,source_type,verdict_memo_at,verdict_memo IS NOT NULL AS has_memo
        FROM hypotheses WHERE deleted_at IS NULL AND archived_at IS NULL AND manager_state='active'
            AND lane IN ('exploration','exploitation','benchmarking') AND id<>'HYP-LEGACY'
            AND derived_from_hypothesis_id IS NULL
        ORDER BY id
    """)
    for hypothesis in rows:
        check_work_budget()
        created = references.utc_time(hypothesis["created_at"])
        if (not created or created > until or not isinstance(hypothesis["id"], str) or not hypothesis["id"]
                or not isinstance(hypothesis["display_id"] or "", str)):
            continue
        artifacts = _artifacts(conn, hypothesis, allowed, until)
        if artifacts is None:
            continue
        key = hypothesis["id"]
        label = hypothesis["display_id"] or key
        if not re.fullmatch(r"(?:H[0-9]{3,12}|HYP-[a-f0-9]{12})", label):
            label = None
        origin = repo.digest([key, label, hypothesis["created_at"], hypothesis["lane"], hypothesis["source_type"],
                              [dict(row) for row in artifacts]])

        def reference(
            kind: str, identity: object, *, issue: str | None = None, strategy: str | None = None,
            artifact: str | None = None,
        ) -> dict:
            if strategy and not re.fullmatch(r"S[0-9]{3,12}", strategy):
                strategy = None
            return {
                "id": repo.digest([origin, kind, identity, issue]), "kind": kind, "hypothesis": label,
                "artifact": artifact, "strategy": strategy, "issue": issue, "trusted": False,
            }

        yield reference("hypothesis", key)
        for source in artifacts:
            issue = "source_time" if references.utc_time(source["created_at"]) < created else None
            yield reference("artifact", source["id"], issue=issue, artifact=source["id"])
        # An inline copy at the same time as a normalized memo is a single
        # reference. Never inspect either body or expose the author's text.
        inline = references.utc_time(hypothesis["verdict_memo_at"]) if hypothesis["has_memo"] else None
        for memo in conn.execute("""
            SELECT id,written_at FROM hypothesis_verdict_memos WHERE hypothesis_id=? ORDER BY id
        """, (key,)):
            check_work_budget()
            written = references.utc_time(memo["written_at"])
            if (isinstance(memo["id"], str) and memo["id"] and written and written <= until
                    and (seal is None or written < seal)):
                if inline == written:
                    inline = None
                yield reference("memo", ["normalized", *memo], issue="source_time" if written < created else None)
        if inline and inline <= until and (seal is None or inline < seal):
            yield reference("memo", ["inline", hypothesis["verdict_memo_at"]],
                            issue="source_time" if inline < created else None)
        for row, issue in _results(conn, hypothesis, created, until, seal):
            yield reference("backtest", row, issue=issue, strategy=row["strategy_id"])


def _page(conn: sqlite3.Connection, query: Query, *, pending: bool) -> dict:
    until = datetime.fromisoformat(query.until())
    saved = dict(conn.execute("""
        SELECT r.id,i.created_at FROM research_historical_references r
        JOIN research_historical_imports i ON i.preview_digest=r.preview_digest
    """))
    anchor = query.cursor
    items = []
    for item in _references(conn, until):
        stamp = saved.get(item["id"])
        if not pending:
            at = references.utc_time(stamp)
            if not at or at > until:
                continue
        if anchor is not None:
            if item["id"] == anchor:
                anchor = None
            continue
        if pending and stamp is not None:
            continue
        if len(items) == query.limit:
            return {"items": items, "next_cursor": items[-1]["id"]}
        items.append(item)
    if anchor is not None:
        raise MissionError(_CHANGED)
    return {"items": items, "next_cursor": None}


def list_history(query: Query) -> dict:
    retrieval._require_enabled()
    with retrieval._bounded("historical lookup"), get_db() as conn:
        conn.execute("BEGIN")
        return _page(conn, query, pending=False)


def _preview(conn: sqlite3.Connection, query: Query) -> dict:
    result = _page(conn, query, pending=True)
    return {**result, "preview_digest": repo.digest([query.model_dump(mode="json"), result])}


def preview(query: Query) -> dict:
    retrieval._require_enabled()
    with retrieval._bounded("historical preview"), get_db() as conn:
        conn.execute("BEGIN")
        return _preview(conn, query)


def save(command: Save) -> dict:
    retrieval._require_enabled()
    query = Query(**command.model_dump(exclude={"preview_digest"}))
    digest = command.preview_digest
    scope = repo.digest(query.model_dump(mode="json"))
    with get_db() as conn, retrieval._bounded("historical import"):
        conn.execute("BEGIN")
        receipt = conn.execute(
            "SELECT saved FROM research_historical_imports WHERE preview_digest=? AND scope_digest=?", (digest, scope),
        ).fetchone()
        if receipt:
            return {"saved": receipt["saved"]}
        result = _preview(conn, query)
        if not result["items"] or digest != result["preview_digest"]:
            raise MissionError(_CHANGED)
        # Upgrade this same snapshot to a writer. In WAL mode a concurrent
        # commit invalidates it instead of letting a stale preview through.
        check_work_budget()
        retrieval._require_enabled()
        try:
            conn.execute("INSERT INTO research_historical_imports VALUES (?,?,?,?)",
                         (digest, scope, policy.now(), len(result["items"])))
            conn.executemany(
                "INSERT INTO research_historical_references VALUES (?,?)",
                [(item["id"], digest) for item in result["items"]],
            )
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise MissionError(_CHANGED) from exc
            raise
        return {"saved": len(result["items"])}
