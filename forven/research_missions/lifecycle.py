"""Mission transitions shared by the operator and the existing agent worker."""

from __future__ import annotations

import sqlite3

from forven.research_missions import authority, budgets, dispatch, experiments, ledger, lineage, repository as repo
from forven.research_missions.models import Blocked, MissionError, TERMINAL


def plan(conn: sqlite3.Connection, mission: sqlite3.Row, timestamp: str) -> sqlite3.Row:
    prior = repo.latest(conn, mission["id"])
    scope = repo.scope(mission)
    if prior and prior["scope_digest"] == repo.digest(scope):
        return prior
    if prior:
        conn.execute(
            """UPDATE research_experiments SET state='closed',conclusion=COALESCE(conclusion,'untested'),
               reason=COALESCE(reason,'superseded') WHERE id=? AND state NOT IN ('closed','cancelled')""",
            (prior["id"],),
        )
    claim, control, trades = experiments.CLAIM, experiments.CONTROL, experiments.MINIMUM_TRADES
    if mission["subject"] == "setting":
        from forven.research_missions import settings_study

        # The original storage column is NOT NULL. Zero represents an
        # inapplicable floor, never a measured sample or a passing trade gate.
        claim, control, trades = settings_study.CLAIM, settings_study.CONTROL, 0
    conn.execute(
        """INSERT INTO research_experiments
           (id,mission_id,hypothesis_id,revision,parent_id,claim,control,minimum_trades,
            scope_json,scope_digest,state,authored_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,'planned',?)""",
        (repo.new_id(), mission["id"], repo.new_id(), prior["revision"] + 1 if prior else 1,
         prior["id"] if prior else None, claim, control, trades,
         repo.encode(scope), repo.digest(scope), timestamp),
    )
    return repo.latest(conn, mission["id"])


def check_trials(conn: sqlite3.Connection, experiment_id: str) -> int:
    """Never infer that a missing trial receipt means a preview did not happen."""
    row = conn.execute(
        """SELECT COUNT(*) FILTER(WHERE kind='preview_started') started,
                  COUNT(*) FILTER(WHERE kind='preview') completed
           FROM research_evidence WHERE experiment_id=?""", (experiment_id,),
    ).fetchone()
    if row["started"] != row["completed"] or row["completed"] > 4:
        raise Blocked("preview_unknown", "A previous preview has no verified receipt. Close or revise the comparison.")
    return row["completed"]


def enqueue(
    conn: sqlite3.Connection, mission: sqlite3.Row, experiment: sqlite3.Row, timestamp: str,
) -> dict:
    """Admit, assign, link and queue one task under the command or recovery transaction."""
    lineage.admit_candidate(conn, mission)
    authority.validate_scope(conn, mission, experiment)
    check_trials(conn, experiment["id"])
    budgets.admit(conn, mission, experiment)
    dispatch.check_history(conn, mission["id"])
    previous = repo.current_attempt(conn, mission["id"])
    if previous:
        if previous["status"] != "paused" or previous["experiment_id"] != experiment["id"]:
            raise MissionError("Wait for the outstanding worker to acknowledge the stop.")
        dispatch.resume(conn, previous["task_id"])
        conn.execute(
            "UPDATE research_attempts SET status='queued',updated_at=?,failure_class=NULL WHERE id=?",
            (timestamp, previous["id"]),
        )
        task_id, attempt_id = previous["task_id"], previous["id"]
    else:
        number = conn.execute(
            "SELECT COUNT(*)+1 FROM research_attempts WHERE experiment_id=?", (experiment["id"],),
        ).fetchone()[0]
        key = f"{mission['id']}/{experiment['id']}/paired/{number}"
        attempt_id = repo.new_id()
        task_id = dispatch.enqueue(
            conn, mission_id=mission["id"], experiment_id=experiment["id"], attempt_id=attempt_id,
            dispatch_key=key, now=timestamp,
        )
        display = conn.execute("SELECT display_id FROM agent_tasks WHERE id=?", (task_id,)).fetchone()[0]
        conn.execute(
            """INSERT INTO research_attempts
               (id,mission_id,experiment_id,step,attempt_number,dispatch_key,task_id,task_display_id,role,
                status,created_at,updated_at) VALUES(?,?,?,'paired',?,?,?,?,?,'queued',?,?)""",
            (attempt_id, mission["id"], experiment["id"], number, key, task_id, display, dispatch.AGENT,
             timestamp, timestamp),
        )
    conn.execute(
        """UPDATE research_experiments SET state=CASE WHEN consumed_at IS NOT NULL THEN 'running'
               WHEN plan_json IS NULL THEN 'planned' ELSE 'declared' END,reason=NULL,conclusion=NULL WHERE id=?""",
        (experiment["id"],),
    )
    return {"experiment_id": experiment["id"], "attempt_id": attempt_id, "task_id": task_id}


def finish_attempt(
    conn: sqlite3.Connection, attempt: sqlite3.Row, status: str, timestamp: str,
    *, code: str | None = None, reason: str | None = None, output: dict | None = None,
) -> None:
    task_status = {"paused": "mission_paused", "interrupted": "blocked", "completed": "done"}.get(status, status)
    try:
        dispatch.finish(conn, attempt["task_id"], status=task_status, now=timestamp, reason=reason, output=output)
    except dispatch.DispatchBlocked as exc:
        if status == "completed":
            raise
        # Do not touch a replaced, removed or independently terminal task.
        repo.event(conn, attempt["mission_id"], "task_unavailable", timestamp,
                   reason=str(exc), payload={"attempt_id": attempt["id"], "code": exc.code})
        if status == "paused":
            status, code = "blocked", exc.code
    conn.execute(
        """UPDATE research_attempts SET status=?,failure_class=?,lease=NULL,lease_until=NULL,
               updated_at=?,ended_at=? WHERE id=?""",
        (status, code, timestamp, None if status == "paused" else timestamp, attempt["id"]),
    )


def request_stop(
    conn: sqlite3.Connection, mission_id: str, timestamp: str, *, pause: bool, reason: str,
) -> None:
    attempt = repo.current_attempt(conn, mission_id)
    if not attempt:
        return
    if attempt["status"] in {"running", "stopping"}:
        conn.execute("UPDATE research_attempts SET status='stopping',updated_at=? WHERE id=?",
                     (timestamp, attempt["id"]))
    elif not pause or attempt["status"] != "paused":
        finish_attempt(conn, attempt, "paused" if pause else "cancelled", timestamp, reason=reason)


def hold_unconfirmed(conn: sqlite3.Connection, attempt: sqlite3.Row, timestamp: str) -> None:
    for row in conn.execute(
        "SELECT id,state FROM research_reservations WHERE task_id=? AND state IN ('reserved','dispatched')",
        (attempt["task_id"],),
    ).fetchall():
        if row["state"] == "reserved":
            ledger.release_unsent(conn, row["id"], timestamp)
        else:
            ledger.held(conn, row["id"], "unconfirmed_request", timestamp)


def acknowledge(conn: sqlite3.Connection, mission: sqlite3.Row, attempt: sqlite3.Row, timestamp: str) -> None:
    hold_unconfirmed(conn, attempt, timestamp)
    status = "paused" if mission["state"] == "paused" else "cancelled"
    finish_attempt(conn, attempt, status, timestamp, reason=mission["reason"])
    repo.event(conn, mission["id"], "stop_acknowledged", timestamp, payload={"attempt_id": attempt["id"]})


def block_experiment(conn: sqlite3.Connection, experiment: sqlite3.Row, code: str) -> None:
    conn.execute(
        """UPDATE research_experiments SET state='blocked',conclusion='untested',reason=?
           WHERE id=? AND state NOT IN ('closed','cancelled')""", (code, experiment["id"]),
    )


def block(
    conn: sqlite3.Connection, mission: sqlite3.Row, timestamp: str, exc: Blocked,
) -> None:
    if mission["state"] != "active":
        return
    attempt = repo.current_attempt(conn, mission["id"])
    if attempt:
        hold_unconfirmed(conn, attempt, timestamp)
        finish_attempt(conn, attempt, "blocked", timestamp, code=exc.code, reason=str(exc))
    experiment = repo.latest(conn, mission["id"])
    if experiment:
        block_experiment(conn, experiment, exc.code)
    repo.change(conn, mission, "blocked", "blocked", timestamp, reason=str(exc), payload={"code": exc.code})


def end(
    conn: sqlite3.Connection, mission: sqlite3.Row, state: str, action: str, timestamp: str,
    *, reason: str, command_id: str | None = None, actor: str = "worker",
) -> None:
    """Finish a stopped comparison without inventing a measurement or forgiving pending spend."""
    if state not in TERMINAL:
        raise ValueError("A stop requires a terminal state")
    request_stop(conn, mission["id"], timestamp, pause=False, reason=reason)
    experiment = repo.latest(conn, mission["id"])
    summary = mission["summary"]
    if experiment and not experiment["report_json"]:
        conn.execute(
            """UPDATE research_experiments SET state=?,conclusion='untested',reason=COALESCE(reason,?)
               WHERE id=? AND state NOT IN ('closed','cancelled')""",
            ("closed" if state == "completed" else "cancelled", action, experiment["id"]),
        )
    if not summary:
        count = conn.execute(
            "SELECT COUNT(*) FROM research_evidence WHERE mission_id=? AND kind='preview'", (mission["id"],),
        ).fetchone()[0]
        summary = f"Untested. No verified paired result. {count} preview receipts retained at stop."
    repo.change(conn, mission, state, action, timestamp, reason=reason, summary=summary,
                command_id=command_id, actor=actor)


def expire(conn: sqlite3.Connection, mission: sqlite3.Row, timestamp: str) -> None:
    end(conn, mission, "expired", "expire", timestamp, reason="The absolute mission deadline elapsed.")
