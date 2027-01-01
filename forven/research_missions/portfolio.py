"""Explicit, paper-only research. No providers, strategy mutations or scheduling."""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
import sqlite3
import time
from typing import Literal

from pydantic import Field, model_validator

from forven.db import get_db
from forven.research_missions import paper_windows, policy, repository as repo
from forven.research_missions.models import MissionError, OPERATOR, Request
from forven.work_budget import WorkDeadlineExceeded, check_work_budget, work_budget

_CHANGED = "The paper evidence changed. Run a new paper check before deciding."
_DISABLED = "Paper portfolio research requires a separate opt-in on the disarmed research profile."
_MARKET = "Paper portfolio"
_PENDING = "Unresolved. The prediction needs a full new week of comparable paper observations."
_NO_ACTION = "This records a research question only. No change to a strategy, setting or allocation is authorized."


class Scan(Request):
    include_previous: bool = False


class _RevisedObservation(MissionError):
    """A successful recomputation produced a different evidence digest."""


class Decision(Request):
    expected_version: int = Field(ge=1, le=2_147_483_647)
    evidence_digest: str = Field(pattern="^[0-9a-f]{64}$")
    action: Literal["dismiss", "draft"]
    reason: Literal["already_investigating", "insufficient_evidence", "outside_scope"] | None = None

    @model_validator(mode="after")
    def validate_reason(self) -> Decision:
        if (self.action == "dismiss") != (self.reason is not None):
            raise ValueError("Choose a reason only when dismissing.")
        return self


def enabled() -> bool:
    return policy.portfolio_enabled()


def proposals_enabled() -> bool:
    return policy.proposals_enabled()


def _require(*, proposals: bool = False) -> None:
    if not enabled():
        raise MissionError(_DISABLED, 503)
    if proposals and not proposals_enabled():
        raise MissionError("Paper research proposals are switched off.", 503)


@contextmanager
def _budget(seconds: int = 8) -> Iterator[None]:
    try:
        with work_budget(time.monotonic() + seconds), paper_windows.book_cache():
            yield
            check_work_budget()
    except WorkDeadlineExceeded as exc:
        raise MissionError("The paper check timed out. No partial report was saved.", 408) from exc


def _day(stamp: str, days: int = 0) -> str:
    midnight = datetime.fromisoformat(stamp).replace(hour=0, minute=0, second=0, microsecond=0)
    return (midnight + timedelta(days=days)).isoformat(timespec="microseconds")


def _begin_write(conn: sqlite3.Connection) -> None:
    """Leave the verification snapshot and acquire a short, bounded writer."""
    conn.commit()
    conn.execute("PRAGMA busy_timeout=1000")
    check_work_budget()
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise MissionError("The profile is busy. Check the latest report before retrying.", 423) from exc
        raise
    check_work_budget()


def _measure(conn: sqlite3.Connection, end: str) -> dict:
    check_work_budget()
    try:
        from forven.research_missions import paper_observation

        data = paper_observation.observe(conn, end)
        if (data["end"] != end or data["start"] != _day(end, -7) or end > policy.now()):
            raise MissionError(_CHANGED)
        return {**data, "id": repo.digest(data)}
    except WorkDeadlineExceeded:
        raise
    except (ImportError, LookupError, TypeError, ValueError, ArithmeticError, OSError, sqlite3.DatabaseError) as exc:
        raise MissionError("Paper data or the observation service is unavailable. No issue was inferred.", 503) from exc


def _store(conn: sqlite3.Connection, item: dict, now: str, *, body: str | None = None) -> None:
    inserted = conn.execute("""
        INSERT INTO research_portfolio_observations
            (id,cohort,window_start,window_end,metric_version,evidence_revision,body_json,created_at)
        VALUES(:id,:cohort,:start,:end,:metric_version,:evidence_revision,:body,:now)
        ON CONFLICT(id) DO NOTHING
    """, {**item, "body": body or repo.encode(item), "now": now})
    repo.capture(conn, "observation", inserted)


def _load(conn: sqlite3.Connection, identity: str, cache: dict[str, dict]) -> dict:
    row = conn.execute("SELECT * FROM research_portfolio_observations WHERE id=?", (identity,)).fetchone()
    if not row or row["window_end"] > policy.now():
        raise MissionError("This paper observation is unavailable.", 404)
    end = row["window_end"]
    if end not in cache:
        cache[end] = _measure(conn, end)
    item = cache[end]
    if item["id"] != identity:
        raise _RevisedObservation(_CHANGED)
    if repo.encode(item) != row["body_json"]:
        raise MissionError(_CHANGED)
    return item


def _saved_window(conn: sqlite3.Connection, end: str, cache: dict[str, dict]) -> dict:
    # A correction can be reverted. Replaying a saved digest is idempotent,
    # so insertion order cannot tell which revision matches today's sources.
    cache[end] = _measure(conn, end)
    return _load(conn, cache[end]["id"], cache)


def observation(identity: str) -> dict:
    _require()
    with get_db() as conn, _budget():
        conn.execute("BEGIN")
        item = _load(conn, identity, {})
        _require()
        return item


def _issues(item: dict) -> dict[str, dict]:
    assessed = set(item["assessed_keys"])
    return {issue["key"]: issue for issue in item["issues"]
            if issue["route"] == "brain" and issue["eligible"] is True
            and issue["key"] in assessed}


def _pairs(prior: dict, current: dict) -> dict[str, dict]:
    if (prior["end"] != current["start"] or prior["cohort"] != current["cohort"]
            or prior["metric_version"] != current["metric_version"] or not current["members"]):
        return {}
    old = _issues(prior)
    result = {}
    for key, issue in _issues(current).items():
        if key not in old:
            continue
        identity = repo.digest([current["cohort"], current["metric_version"], key])
        result[identity] = {
            **issue, "previous_evidence": old[key]["evidence"],
            "prior_id": prior["id"], "current_id": current["id"],
            "members": current["members"], "start": prior["start"], "end": current["end"],
            "control": "Keep the paper cohort unchanged and measure the same issue over a fresh week.",
            "prediction": "The same issue will meet its original threshold in the first full week after starting.",
            "cost_microusd": 0, "authority": _NO_ACTION,
            # This observation-only path cannot cite unqualified historical research.
            "finding_ids": [], "contrary": "No qualified research citations. Check the paper alternatives and limitations.",
        }
    return result


_LATEST = """SELECT p.* FROM research_proposals p
             WHERE NOT EXISTS(SELECT 1 FROM research_proposals n WHERE n.id=p.id AND n.version>p.version)"""


def _record(conn: sqlite3.Connection, data: dict) -> None:
    inserted = conn.execute("""
        INSERT INTO research_proposals
        (id,version,issue_key,evidence_digest,prior_id,current_id,state,reason,recheck_at,mission_id,created_at,expires_at)
        VALUES (:id,:version,:issue_key,:evidence_digest,:prior_id,:current_id,:state,:reason,:recheck_at,:mission_id,
                :created_at,:expires_at)
    """, data)
    repo.capture(conn, "proposal", inserted)


def _proposal_records(conn: sqlite3.Connection, prior: dict, current: dict, now: str) -> list[dict]:
    records = []
    cache = {prior["end"]: prior, current["end"]: current}
    for key, pair in _pairs(prior, current).items():
        check_work_budget()
        existing = conn.execute(_LATEST + " AND p.issue_key=?", (key,)).fetchone()
        digest = repo.digest(pair)
        if existing and existing["created_at"] > now:
            raise MissionError(_CHANGED)
        if existing and (
            existing["evidence_digest"] == digest
            or (existing["recheck_at"] and current["end"] < existing["recheck_at"])
        ):
            continue
        if existing and existing["mission_id"]:
            previous = repo.get(conn, existing["mission_id"])
            # Control-plane-only profiles have no worker to persist expiry.
            # Never mutate an old mission on a scan or replace a live trial.
            if previous["state"] in ("cancelled", "completed"):
                recheck = _day(previous["updated_at"], 15)
            elif previous["state"] == "draft":
                recheck = _day(existing["expires_at"], 14)
            else:
                recheck = _day(previous["deadline"], 14)
            if current["end"] < recheck:
                continue
            if previous["state"] == "completed":
                # Only verified unresolved trials or a confirmed change to
                # the recorded evidence can reopen. An outage cannot.
                try:
                    result, observation_id = _follow_up(conn, existing, cache)
                except _RevisedObservation:
                    pass
                else:
                    if result != "unresolved" or observation_id is None:
                        continue
        records.append({
            "id": existing["id"] if existing else repo.new_id(), "version": existing["version"] + 1 if existing else 1,
            "issue_key": key, "evidence_digest": digest, "state": "open", "reason": None, "recheck_at": None,
            "mission_id": None, "expires_at": _day(current["end"], 1),
            "prior_id": prior["id"], "current_id": current["id"],
        })
    return records


def _verify(conn: sqlite3.Connection, row: sqlite3.Row, cache: dict[str, dict]) -> dict:
    first = _load(conn, row["prior_id"], cache)
    second = _load(conn, row["current_id"], cache)
    pair = _pairs(first, second).get(row["issue_key"])
    if (not pair or repo.digest(pair) != row["evidence_digest"]
            or row["expires_at"] != _day(second["end"], 1)):
        raise MissionError(_CHANGED)
    return pair


def _check_current(conn: sqlite3.Connection, issue: dict) -> None:
    from forven.research_missions.paper_records import membership_changed

    if membership_changed(conn, issue["end"], policy.now()):
        raise MissionError(_CHANGED)


def _view(conn: sqlite3.Connection, row: sqlite3.Row, cache: dict[str, dict], now: str) -> dict:
    item = {key: row[key] for key in (
        "id", "version", "state", "created_at", "expires_at", "reason", "recheck_at", "mission_id",
    )}
    last = conn.execute("""SELECT reason,recheck_at FROM research_proposals
                           WHERE id=? AND state='dismissed' AND version<? ORDER BY version DESC LIMIT 1""",
                        (row["id"], row["version"])).fetchone()
    item["prior_decision"] = dict(last) if last else None
    previous = conn.execute("""SELECT mission_id FROM research_proposals
                              WHERE id=? AND state='drafted' AND version<? ORDER BY version DESC LIMIT 1""",
                            (row["id"], row["version"])).fetchone()
    item["prior_mission_id"] = previous["mission_id"] if previous else None
    item.update(stale=True, issue=None, evidence_digest=None, follow_up=None, follow_up_id=None)
    if row["state"] == "open" and not row["created_at"] <= now < row["expires_at"]:
        return item
    try:
        issue = _verify(conn, row, cache)
        if row["state"] == "open":
            _check_current(conn, issue)
        if row["mission_id"]:
            item["follow_up"], item["follow_up_id"] = _follow_up(conn, row, cache)
    except MissionError as exc:
        if exc.status not in (404, 409):
            raise
    else:
        item.update(stale=False, issue=issue, evidence_digest=row["evidence_digest"])
    return item


def _get(conn: sqlite3.Connection, identity: str) -> sqlite3.Row:
    row = conn.execute(_LATEST + " AND p.id=?", (identity,)).fetchone()
    if not row:
        raise MissionError("Proposal unavailable on this profile.", 404)
    return row


def list_proposals(identity: str | None = None, *, version: int = 0, cursor: int = 0) -> dict:
    if (version and not identity) or (cursor and identity):
        raise MissionError("Select a proposal version or a page.", 422)
    active = enabled()
    can_propose = proposals_enabled()
    state = {"enabled": active, "proposals_enabled": can_propose, "items": [], "observation": None, "next_cursor": None,
             "reason": None if active else _DISABLED}
    if not active:
        if identity:
            raise MissionError(_DISABLED, 503)
        return state
    with get_db() as conn, _budget(25):
        conn.execute("BEGIN")
        cache: dict[str, dict] = {}
        now = policy.now()
        latest = conn.execute("""SELECT window_end FROM research_portfolio_observations
            WHERE window_end<=? ORDER BY window_end DESC LIMIT 1""", (now,)).fetchone()
        if latest:
            try:
                state["observation"] = _saved_window(conn, latest["window_end"], cache)
            except MissionError as exc:
                if exc.status not in (404, 409):
                    raise
                state["reason"] = _CHANGED
        if can_propose:
            if identity and version:
                rows = conn.execute("""SELECT * FROM research_proposals
                    WHERE id=? AND version=? AND state='drafted'""", (identity, version)).fetchall()
                if not rows:
                    raise MissionError("The linked proposal version is unavailable.", 404)
            elif identity:
                rows = [_get(conn, identity)]
            else:
                rows = conn.execute(
                    _LATEST + " AND (?=0 OR p.sequence<?) ORDER BY p.sequence DESC LIMIT 11", (cursor, cursor)
                ).fetchall()
            state["items"] = [_view(conn, row, cache, now) for row in rows[:10]]
            if len(rows) > 10:
                state["next_cursor"] = str(rows[9]["sequence"])
        _require(proposals=can_propose or bool(identity))
    return state


def scan(request: Scan, *, guard: Callable[[sqlite3.Connection], None] | None = None) -> dict:
    """Explicit observations only. Never backfill a proposal from a repeated window."""
    with get_db() as conn, _budget(20 if request.include_previous else 8):
        return _scan(conn, request, guard, {})


def _scan(
    conn: sqlite3.Connection, request: Scan, guard: Callable[[sqlite3.Connection], None] | None,
    cache: dict[str, dict],
) -> dict:
    """Leave a verified writer open. A cache may only cross commits on this
    connection while its data_version is unchanged.
    """
    _require()
    stamp = policy.now()
    end = _day(stamp)
    proposing = proposals_enabled()
    conn.execute("BEGIN")
    version = conn.execute("PRAGMA data_version").fetchone()[0]
    if guard:
        guard(conn)
    current = _measure(conn, end)
    prior = None
    previous_changed = False
    if request.include_previous:
        prior = _measure(conn, current["start"])
    elif proposing:
        row = conn.execute("""SELECT id FROM research_portfolio_observations
            WHERE cohort=? AND window_end=? ORDER BY sequence DESC LIMIT 1""",
                           (current["cohort"], current["start"])).fetchone()
        if row:
            try:
                prior = _saved_window(conn, current["start"], {})
            except MissionError as exc:
                if exc.status not in (404, 409):
                    raise
                previous_changed = True
    records = _proposal_records(conn, prior, current, stamp) if proposing and prior else []
    encoded = {item["id"]: repo.encode(item) for item in (prior, current) if item}
    _begin_write(conn)
    now = policy.now()
    if _day(now) != end or version != conn.execute("PRAGMA data_version").fetchone()[0]:
        raise MissionError(_CHANGED)
    if prior:
        _store(conn, prior, now, body=encoded[prior["id"]])
    _store(conn, current, now, body=encoded[current["id"]])
    for record in records:
        _record(conn, {**record, "created_at": now})
    if guard:
        guard(conn)
    _require(proposals=proposing)
    cache[current["end"]] = current
    if prior:
        cache[prior["end"]] = prior
    return {"id": current["id"], "previous_id": prior["id"] if prior else None,
            "previous_changed": previous_changed}


def _draft(conn: sqlite3.Connection, row: sqlite3.Row, now: str, *, actor: str = OPERATOR) -> str:
    identity = repo.new_id()
    conn.execute("""
        INSERT INTO research_missions
        (id,objective,origin,owner,state,version,market,timeframe,source,rule_digest,
         max_experiments,max_tokens,max_cost_microusd,deadline,summary,created_at,updated_at,initiator)
        VALUES(?,?,'operator',?,'draft',1,?,'7d','local',?,1,0,0,?,?,?,?,?)
    """, (identity, "Will the recorded paper portfolio gap persist over a fresh week?", OPERATOR, _MARKET,
          row["evidence_digest"], _day(now, 15), _PENDING, now, now, actor))
    repo.event(conn, identity, "create", now, actor=actor, payload={
        "proposal_id": row["id"], "version": row["version"], "evidence_digest": row["evidence_digest"],
    })
    return identity


def decide(identity: str, command: Decision) -> dict:
    """A version is its own idempotency key. Replays cannot dispatch or mint a new draft."""
    _require(proposals=True)
    with get_db() as conn, _budget():
        conn.execute("BEGIN")
        version = conn.execute("PRAGMA data_version").fetchone()[0]
        row = _get(conn, identity)
        state = "drafted" if command.action == "draft" else "dismissed"

        def replay(item: sqlite3.Row) -> bool:
            if item["state"] == "drafted" and repo.get(conn, item["mission_id"])["initiator"] != OPERATOR:
                return False
            return (item["state"] == state and item["version"] == command.expected_version + 1
                    and item["reason"] == command.reason and item["evidence_digest"] == command.evidence_digest)

        if replay(row):
            _require(proposals=True)
            return {"state": state, "mission_id": row["mission_id"]}
        if (row["state"] != "open" or row["version"] != command.expected_version
                or row["evidence_digest"] != command.evidence_digest
                or not row["created_at"] <= policy.now() < row["expires_at"]):
            raise MissionError("This proposal changed or expired. Refresh the paper report.")
        issue = _verify(conn, row, {})
        # Another tab may have made the identical decision while this tab
        # checked the weeks. Prefer its receipt to a stale-snapshot error.
        _begin_write(conn)
        _require(proposals=True)
        latest = _get(conn, identity)
        if replay(latest):
            return {"state": state, "mission_id": latest["mission_id"]}
        if latest != row or version != conn.execute("PRAGMA data_version").fetchone()[0]:
            raise MissionError(_CHANGED)
        _check_current(conn, issue)
        now = policy.now()
        if not row["created_at"] <= now < row["expires_at"]:
            raise MissionError(_CHANGED)
        mission_id = _draft(conn, row, now) if command.action == "draft" else None
        _record(conn, {
            **dict(row), "state": state, "version": row["version"] + 1, "created_at": now,
            "mission_id": mission_id, "reason": command.reason,
            # Two complete new windows after the dismissal. Overlapping days
            # cannot reopen it the next morning.
            "recheck_at": _day(now, 15) if state == "dismissed" else None,
        })
        _require(proposals=True)
        return {"state": state, "mission_id": mission_id}


def is_paper_mission(mission: sqlite3.Row) -> bool:
    return mission["market"] == _MARKET


def _proposal_for(conn: sqlite3.Connection, mission: sqlite3.Row) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM research_proposals WHERE mission_id=?", (mission["id"],)).fetchone()
    if (not row or row["state"] != "drafted" or row["evidence_digest"] != mission["rule_digest"]
            or mission["max_tokens"] or mission["max_cost_microusd"] or mission["max_experiments"] != 1):
        raise MissionError("The paper mission is no longer linked to verified evidence.")
    return row


def _due(conn: sqlite3.Connection, mission_id: str) -> str | None:
    start = conn.execute(
        "SELECT created_at FROM research_events WHERE mission_id=? AND action='start' AND actor IN ('operator','assisted','autonomous')",
        (mission_id,),
    ).fetchone()
    # Count seven complete days strictly after the decision. Never choose a
    # more favorable date based on what happened after the operator started.
    return _day(start["created_at"], 8) if start else None


def mission_fields(conn: sqlite3.Connection, mission: sqlite3.Row, due: bool) -> dict:
    row = _proposal_for(conn, mission)
    state = mission["state"]
    actions = []
    next_action = "Return to the proposal to inspect the evidence."
    if not due and state in ("draft", "active"):
        actions.append("cancel")
        if proposals_enabled():
            if state == "draft":
                if row["expires_at"] > policy.now():
                    actions.append("start")
                    next_action = "Start separately to freeze the next full week. This queues no agent or order."
                else:
                    next_action = "The draft's evidence expired before start. Cancel it and check fresh evidence."
            elif (end := _due(conn, mission["id"])):
                if policy.now() >= end:
                    actions.append("close")
                    next_action = "Close with report to check the predeclared week. Insufficient evidence stays unresolved."
                else:
                    next_action = f"Check the frozen week after {end[:10]} UTC. No background work runs."
        else:
            next_action = "Paper proposals are off. You can still cancel this mission."
    if mission["initiator"] != OPERATOR and state == "active":
        actions = ["cancel"]
        next_action = (mission["reason"] or
                       "The delegated check requires its original grant and a complete fresh week. You can cancel it.")
    if state == "blocked" and not due:
        actions = ["cancel"]
        next_action = "No verified outcome was saved. You can cancel this check without selecting a later week."
    return {"subject": "portfolio", "proposal_id": row["id"], "proposal_version": row["version"],
            "allowed_actions": actions, "next_action": next_action}


def _outcome(issue: dict, current: dict, future: dict) -> str:
    if (current["cohort"] != future["cohort"] or current["metric_version"] != future["metric_version"]
            or issue["key"] not in future["assessed_keys"] or future["start"] < current["end"]):
        return "unresolved"
    return "persisted" if issue["key"] in _issues(future) else "not_repeated"


def _follow_up(conn: sqlite3.Connection, row: sqlite3.Row, cache: dict[str, dict]) -> tuple[str, str | None]:
    saved = conn.execute("SELECT * FROM research_proposal_outcomes WHERE mission_id=?", (row["mission_id"],)).fetchone()
    if not saved:
        return "unresolved", None
    item = _load(conn, saved["observation_id"], cache)
    current = _load(conn, row["current_id"], cache)
    issue = _verify(conn, row, cache)
    result = _outcome(issue, current, item)
    if _due(conn, row["mission_id"]) != item["end"] or result != saved["outcome"]:
        raise MissionError(_CHANGED)
    return result, item["id"]


@_budget()
def apply_mission(
    conn: sqlite3.Connection, mission: sqlite3.Row, action: str, now: str, command_id: str, reason: str | None,
    *, actor: str = OPERATOR, cache: dict[str, dict] | None = None,
) -> None:
    """The existing command service checks the actor, action, version, deadline and receipt."""
    _require(proposals=True)
    row = _proposal_for(conn, mission)
    if cache is None:
        cache = {}
    issue = _verify(conn, row, cache)
    if action == "start":
        _check_current(conn, issue)
        if not row["created_at"] <= now <= policy.now() < row["expires_at"]:
            raise MissionError(_CHANGED)
        repo.change(conn, mission, "active", "start", now, actor=actor, command_id=command_id,
                    summary=_PENDING, payload={"proposal_id": row["id"], "through": _day(now, 8)})
    elif action == "close":
        end = _due(conn, mission["id"])
        if not end or end > now:
            raise MissionError(_PENDING)
        future = cache.get(end) or _measure(conn, end)
        _store(conn, future, now)
        outcome = _outcome(issue, _load(conn, row["current_id"], cache), future)
        conn.execute("""INSERT INTO research_proposal_outcomes(mission_id,observation_id,outcome,created_at)
                        VALUES(?,?,?,?)""", (mission["id"], future["id"], outcome, now))
        repo.change(conn, mission, "completed", "close", now, reason=reason, actor=actor, command_id=command_id,
                    summary="The paper observation was saved. Check the proposal for the current verified outcome.",
                    payload={"observation_id": future["id"]})
    else:
        raise MissionError("Unsupported paper mission action.")
    _require(proposals=True)
