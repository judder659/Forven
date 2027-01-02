"""Commission one exact, independently reviewed rule in the ordinary creation queue.

The discovery coordinator verifies the live grant, reviewer and fresh local
inputs. This writer only replays receipts. It never runs a preview or promotes
a strategy. The original two selection trials follow any resulting candidate.
"""

from __future__ import annotations

from collections.abc import Callable
import json
import re
import sqlite3

from forven import db, strategy_creation
from forven.research_missions import creation_status, declarations, experiments, policy, research_policy
from forven.research_missions.commission import _developer
from forven.research_missions.journal import digest, encode
from forven.research_missions.models import Blocked
from forven.strategies import candidate_checks


class _Hold(ValueError):
    """A public reason to leave the queue unchanged."""


def _permitted(conn: sqlite3.Connection, grant_id: int) -> bool:
    from forven.research_missions.mainnet_discovery import permitted

    return permitted(conn, grant_id)


def _authority(conn: sqlite3.Connection, grant_id: int) -> dict:
    from forven.exchange.risk import admission_halt_reason

    owner = creation_status.status(conn)
    if owner["owner"] != "legacy" or owner["enabled"] is not True:
        raise _Hold("Scheduled strategy creation is unavailable.")
    if research_policy._system(conn)[1] or admission_halt_reason(conn) or not _permitted(conn, grant_id):
        raise _Hold("Discovery authority or account readiness changed.")
    developer = _developer(conn)
    if not developer:
        raise _Hold("The Strategy Developer is unavailable.")
    return {"owner_version": owner["version"], "developer": list(developer)}


def _capacity(conn: sqlite3.Connection) -> None:
    settings = strategy_creation.creation_settings()
    counts = strategy_creation.creation_task_counts(connection=conn)
    if counts["created_today"] >= settings["daily_budget"]:
        raise _Hold("Daily creation budget spent.")
    if counts["in_flight"] >= settings["max_in_flight"]:
        raise _Hold("All shared creation slots are occupied.")
    if (strategy_creation._is_outside_slot(counts["created_today"] + 1, settings["outside_idea_share_pct"])
            and strategy_creation.outside_idea_source_types()):
        raise _Hold("The next creation slot is reserved for outside research.")
    cap = candidate_checks.agent_registration_daily_cap()
    if cap and candidate_checks.agent_registrations_today() >= cap:
        raise _Hold("Daily registration cap reached.")


def _study(plan: dict, report: dict) -> str:
    """Rebuild the exact declaration and its answer without loading candles in the writer."""
    if plan["source"] != "local" or plan["prior_evidence_ids"] != []:
        raise _Hold("Only a new local selection comparison can be commissioned.")
    current = experiments._manifest(market="BTC/USDT", timeframe="4h", source="local", as_of=plan["as_of"])
    for key in ("data_digest", "feed_digest"):
        if not re.fullmatch("[a-f0-9]{64}", plan[key]):
            raise ValueError
        current[key] = plan[key]
    current["declaration"] = declarations.declare(current)
    identity = experiments.plan_digest(current)
    if identity != experiments.plan_digest(plan):
        raise _Hold("The declared comparison changed.")
    answer = experiments.report_from_receipts(current, report["previews"], identity)
    if (answer["conclusion"] != "supported_in_scope" or answer["difference_pp"] <= 0
            or answer["preview_trials"] != 2 or digest(answer) != digest(report)):
        raise _Hold("The comparison has no verified positive selection result.")
    candidate_checks.check_selection_cutoff(created=policy.now(), end_exclusive=current["cutoff"])
    return identity


def _description(plan: dict) -> str:
    return (
        "Register the exact reviewed BTC/USDT 4h pullback candidate for ordinary validation. "
        "The selection comparison is complete. It grants no gate credit and establishes no portfolio benefit. "
        "Call create_hypothesis once with this mechanism, control, disproof, market and timeframe. "
        "Then call forven_create_strategy once with the hypothesis_id, strategy_type=rule_engine, "
        "symbol=BTC/USDT, timeframe=4h and the exact params below. "
        "Do not run further previews, write Python, tune parameters or substitute a different candidate. "
        "Report the registration ID and any failures. Stop if blocked.\n"
        f"Rule: {plan['rule']}\nControl: {plan['control']}\nDisproof: {plan['disproof']}\n"
        f"Selection cutoff: {plan['cutoff']}\nParams: {encode(plan['params'])}"
    )


def verify_active(conn: sqlite3.Connection, task: sqlite3.Row, record: dict) -> None:
    """Recheck on every dispatch and inside the candidate registration transaction."""
    if (task["type"] != strategy_creation.CREATION_TASK_TYPE or task["source"] != "system"
            or task["agent_id"] != strategy_creation.CREATION_AGENT_ID
            or task["status"] not in {"pending", "running"}
            or digest(json.loads(task["input_data"])) != record["payload"]
            or digest([task["title"], task["description"]]) != record["brief"]
            or _authority(conn, record["grant_id"]) != record["authority"]):
        raise _Hold("The original discovery assignment changed.")
    candidate_checks.check_selection_cutoff(created=task["created_at"], end_exclusive=record["cutoff"])


def _submit(
    conn: sqlite3.Connection, grant_id: int, plan: dict, report: dict, signal: str,
    review_digest: str, authorize: Callable[[], bool],
) -> dict:
    from forven.brain import assign_task

    if (type(grant_id) is not int or grant_id <= 0 or signal != "selection:btc_pullback"
            or not re.fullmatch("[a-f0-9]{64}", review_digest) or authorize() is not True):
        raise _Hold("A current grant and independent review are required.")
    authority = _authority(conn, grant_id)
    identity = _study(plan, report)
    # A different grant, clock time or review cannot spend the same observation twice.
    sample = digest([plan["market"], plan["timeframe"], plan["params"], plan["cutoff"]])
    command = digest([grant_id, identity, signal, digest(report), review_digest])
    previous = conn.execute(
        "SELECT command_id, task_id FROM research_mainnet_commissions WHERE study_digest=?", (sample,),
    ).fetchone()
    if previous:
        if previous["command_id"] != command:
            raise _Hold("This selection sample was already commissioned.")
        return {"status": "reused", "reason": None, "task_id": previous["task_id"]}
    _capacity(conn)
    payload = {"origin_mode": strategy_creation.AUTONOMOUS_ORIGIN, "mainnet_commission": command,
               "target_symbol": "BTC/USDT", "target_timeframe": "4h"}
    title = f"Validate reviewed BTC/USDT 4h pullback ({command[:12]})"
    description = _description(plan)
    before = conn.execute("SELECT COALESCE(MAX(id),0) FROM agent_tasks").fetchone()[0]
    task_id = assign_task(
        agent_id=strategy_creation.CREATION_AGENT_ID, task_type=strategy_creation.CREATION_TASK_TYPE,
        source="system", title=title, description=description, input_data=payload, connection=conn,
    )
    task = strategy_creation._creation_task(conn, str(task_id))
    if not task or task_id <= before or task["status"] != "pending" or task["strategy_id"]:
        raise _Hold("The ordinary creation queue could not accept this assignment.")
    receipt = {
        "grant_id": grant_id, "command_id": command, "study_digest": sample, "plan_digest": identity,
        "review_digest": review_digest, "report_digest": digest(report), "signal": signal,
        "task_id": task_id, "task_created": task["created_at"], "authority": authority,
        "payload": digest(payload), "brief": digest([title, description]), "cutoff": plan["cutoff"],
        "parameters": digest(plan["params"]), "trials": 2,
    }
    if authorize() is not True:
        raise _Hold("The reviewed discovery is no longer authorized.")
    verify_active(conn, task, receipt)
    conn.execute("""
        INSERT INTO research_mainnet_commissions(
            grant_id,command_id,study_digest,task_id,task_created,receipt_json,receipt_digest,created_at
        ) VALUES (?,?,?,?,?,?,?,?)
    """, (grant_id, command, sample, task_id, task["created_at"], encode(receipt), digest(receipt), policy.now()))
    return {"status": "queued", "reason": None, "task_id": task_id}


def enqueue(
    conn: sqlite3.Connection, *, grant_id: int, plan: dict, report: dict, signal: str,
    review_digest: str, authorize: Callable[[], bool],
) -> dict:
    """Use the caller's writer and roll back the complete assignment on a late hold."""
    if not conn.in_transaction:
        raise ValueError("Discovery intake requires the coordinator's transaction.")
    conn.execute("SAVEPOINT mainnet_creation")
    try:
        with db.kv_read_scope(connection=conn):
            result = _submit(conn, grant_id, plan, report, signal, review_digest, authorize)
    except BaseException as exc:
        conn.execute("ROLLBACK TO mainnet_creation")
        if not isinstance(exc, (Blocked, ValueError, TypeError, KeyError, RecursionError, sqlite3.IntegrityError)):
            raise
        reason = str(exc) if isinstance(exc, _Hold) else "The reviewed assignment could not be verified."
        result = {"status": "held", "reason": reason, "task_id": None}
    finally:
        conn.execute("RELEASE mainnet_creation")
    return result


from forven.research_missions import commission_record  # noqa: E402

commission_record.register_mainnet_verifier(verify_active)
