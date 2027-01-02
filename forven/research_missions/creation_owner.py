"""Internal transfer rehearsal on an explicitly isolated paper profile.

No entry point here may commission a strategy. The legacy scheduler, CLI and
Brain share the same writer at task insertion. The rehearsal fences that
writer and leaves directed requests subject to the existing shared cap.
Legacy producers recheck the original revision at each task insertion.
There is no live transfer API.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3

from forven import config, db
from forven.research_missions import authority_schema
from forven.research_missions import policy, repository as repo, research_policy
from forven.research_missions.creation_status import CREATION_JOB as _JOB, latest as _latest, status
from forven.research_missions.models import MissionError
from forven.strategy_creation import (
    AUTONOMOUS_ORIGIN,
    CREATION_TASK_TYPE,
    creation_task_counts,
)

install_schema = authority_schema.install_ownership
_FLAG = "FORVEN_RESEARCH_CREATION_REHEARSAL"
_CHANGED = "The creation owner or its saved schedule changed. Inspect the handoff."
_DRAIN = "Drain creation tasks and reconcile their outstanding effects before changing ownership."
_OFF = "Creation ownership rehearsal requires an explicitly isolated paper profile."
_TASK = f"""lower(trim(NEW.type))='{CREATION_TASK_TYPE}' AND (
    coalesce(NEW.source,'system')<>'user' OR CASE WHEN json_valid(NEW.input_data)
    THEN json_extract(NEW.input_data,'$.origin_mode')='{AUTONOMOUS_ORIGIN}' END)"""
_NEW_JOB = f"""(NEW.id='{_JOB}' OR NEW.command='strategy-creation' OR CASE WHEN json_valid(NEW.payload)
               THEN json_extract(NEW.payload,'$.kind')='strategy_creation' END)"""
# Installed only while the test owns the source. An accidental reseed or a
# stale planner cannot re-enable the source between claims or after restart.
_FENCES = {
    "insert": ("INSERT ON agent_tasks", _TASK),
    "resume": (
        "UPDATE ON agent_tasks",
        f"NEW.status IN ('pending','running') AND {_TASK}",
    ),
    "replace": ("INSERT ON scheduler_jobs", _NEW_JOB),
    "change": ("UPDATE ON scheduler_jobs", f"OLD.id='{_JOB}' OR {_NEW_JOB}"),
    "remove": ("DELETE ON scheduler_jobs", f"OLD.id='{_JOB}'"),
}


def _writer(conn: sqlite3.Connection, *, restoring: bool = False) -> None:
    if not conn.in_transaction:
        raise RuntimeError("Ownership requires the caller's immediate transaction.")
    # Reversal must survive a revoked grant and removal of the pilot flags.
    # Retain the disarmed and explicit-profile requirements in both directions.
    home = Path(os.environ.get("FORVEN_HOME", "")).expanduser()
    target = home / "forven.db"
    actual = conn.execute("SELECT file FROM pragma_database_list WHERE name='main'").fetchone()
    if (
        not home.is_absolute()
        or not target.is_file()
        or target.is_symlink()
        or not actual
        or not (db.FORVEN_DB == config.FORVEN_DB == target == Path(actual[0]))
        or any(home.resolve() == (Path.home() / x).resolve() for x in (".forven", ".judex", ".juddex"))
        or config.get_execution_mode() != "paper"
        or any(
            os.getenv(key, "").strip().lower() not in {"", "0", "false", "off", "no"}
            for key in ("FORVEN_ALLOW_MAINNET", "FORVEN_ALLOW_PROPR_LIVE")
        )
    ):
        raise MissionError(_OFF, 503)
    if not restoring and (os.getenv(_FLAG) != "1" or not research_policy.enabled()):
        raise MissionError(_OFF, 503)


@contextmanager
def _atomic(conn: sqlite3.Connection) -> Iterator[None]:
    """Do not leave a partial switch if the caller catches an interrupted handoff."""
    conn.execute("SAVEPOINT creation_handoff")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO creation_handoff")
        raise
    finally:
        conn.execute("RELEASE creation_handoff")


def _job(conn: sqlite3.Connection) -> sqlite3.Row:
    rows = conn.execute(
        """
        SELECT * FROM scheduler_jobs WHERE id=? OR command='strategy-creation'
          OR CASE WHEN json_valid(payload) THEN json_extract(payload,'$.kind')='strategy_creation' END LIMIT 2
    """,
        (_JOB,),
    ).fetchall()
    if len(rows) != 1:
        raise MissionError(_CHANGED)
    row = rows[0]
    try:
        if (
            row["id"] != _JOB
            or row["command"] != "strategy-creation"
            or row["running_since"]
            or row["enabled"] not in (0, 1)
            or row["schedule_type"] != "interval"
            or row["timezone"] != "UTC"
            or not 0 < int(row["schedule_expr"]) <= 86400000
            or json.loads(row["payload"]) != {"kind": "strategy_creation"}
        ):
            raise MissionError(_CHANGED)
    except (TypeError, ValueError, RecursionError) as exc:
        raise MissionError(_CHANGED) from exc
    return row


def _digest(job: sqlite3.Row) -> str:
    return repo.digest({k: job[k] for k in job.keys() if k != "enabled"})


def _drained(conn: sqlite3.Connection) -> None:
    if creation_task_counts(connection=conn)["in_flight"]:
        raise MissionError(_DRAIN)
    rows = conn.execute(
        """
        SELECT id,status FROM agent_tasks WHERE lower(trim(type))=? AND
           (coalesce(source,'system')<>'user' OR CASE WHEN json_valid(input_data)
             THEN json_extract(input_data,'$.origin_mode')=? END) LIMIT 4097
    """,
        (CREATION_TASK_TYPE, AUTONOMOUS_ORIGIN),
    ).fetchall()
    if len(rows) > 4096:
        raise MissionError(_DRAIN)
    for task in rows:
        if (
            task["status"] not in {"done", "completed", "cancelled", "failed"}
            or db.unresolved_agent_call(conn, task["id"])
            or db.tool_outcome_unknown(conn, task["id"])
        ):
            raise MissionError(_DRAIN)
    if conn.execute("""
        SELECT 1 FROM research_grant_usage WHERE scope IN ('synthetic','queue_replay','btc_overlap','btc_range_gap') AND released_at IS NULL
        UNION ALL SELECT 1 FROM research_reservations WHERE state NOT IN ('released','settled') LIMIT 1
    """).fetchone():
        raise MissionError(_DRAIN)


def _verify(conn: sqlite3.Connection, expected: int) -> sqlite3.Row:
    last = _latest(conn)
    if (
        not last
        or type(expected) is not int
        or last["version"] != expected
        or last["owner"] != "missions"
        or _digest(_job(conn)) != last["schedule_digest"]
        or status(conn)["enabled"] is not False
    ):
        raise MissionError(_CHANGED)
    return last


def require_current(conn: sqlite3.Connection, *, version: int, policy_version: int) -> None:
    """Check inside the same transaction as a rehearsed mission admission."""
    _writer(conn)
    last = _verify(conn, version)
    current = research_policy.require(conn, policy_version, mode="autonomous")
    if (
        last["policy_version"] != policy_version
        or last["grant_id"] != current["grant_id"]
        or not {"research_creation_fence_" + kind for kind in _FENCES}
        <= {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    ):
        raise MissionError(_CHANGED)


def transfer(conn: sqlite3.Connection, *, expected_version: int, policy_version: int) -> dict:
    _writer(conn)
    current = research_policy.require(conn, policy_version, mode="autonomous")
    if not set(current["grant"]["scopes"]) & {"synthetic", "queue_replay"}:
        raise MissionError("The grant does not cover an offline comparison.")
    prior = status(conn)
    if type(expected_version) is not int or prior["version"] != expected_version or prior["owner"] != "legacy":
        raise MissionError(_CHANGED)
    job = _job(conn)
    _drained(conn)
    with _atomic(conn):
        conn.execute("UPDATE scheduler_jobs SET enabled=0 WHERE id=?", (_JOB,))
        for kind, (event, test) in _FENCES.items():
            conn.execute(f"""CREATE TRIGGER research_creation_fence_{kind} BEFORE {event} WHEN {test}
                BEGIN SELECT RAISE(ABORT,'Research rehearsal owns scheduled creation'); END""")
        conn.execute(
            """INSERT INTO research_creation_handoffs VALUES(?,'missions',?,?,?,?,?)""",
            (
                expected_version + 1,
                policy_version,
                current["grant_id"],
                _digest(job),
                job["enabled"],
                policy.now(),
            ),
        )
        require_current(conn, version=expected_version + 1, policy_version=policy_version)
        return status(conn)


def handback(conn: sqlite3.Connection, *, expected_version: int) -> dict:
    _writer(conn, restoring=True)
    last = _verify(conn, expected_version)
    _drained(conn)
    job = _job(conn)
    # Invalidate the scheduler's old due-slot compare-and-set, skipping missed
    # intervals without rewriting any independent job or its running marker.
    interval = timedelta(milliseconds=int(job["schedule_expr"]))
    due = datetime.fromisoformat(policy.now()) + interval
    if due.isoformat() == job["next_run_at"]:
        due += interval
    with _atomic(conn):
        for kind in _FENCES:
            conn.execute(f"DROP TRIGGER IF EXISTS research_creation_fence_{kind}")
        conn.execute(
            "UPDATE scheduler_jobs SET enabled=?,next_run_at=? WHERE id=?",
            (last["saved_enabled"], due.isoformat(), _JOB),
        )
        conn.execute(
            """INSERT INTO research_creation_handoffs VALUES(?,'legacy',?,?,?,?,?)""",
            (
                expected_version + 1,
                last["policy_version"],
                last["grant_id"],
                last["schedule_digest"],
                last["saved_enabled"],
                policy.now(),
            ),
        )
        return status(conn)
