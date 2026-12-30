"""A separate operator handoff can attach one exact, already registered developer candidate."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from forven import agent_queue, strategy_creation
from forven.dataeng.coverage import canonical_market_symbol
from forven.db import (
    agent_task_is_mission,
    get_db,
    kv_read_scope,
    task_approval_blocks_resume,
    tool_outcome_unknown,
    unresolved_agent_call,
)
from forven.gauntlet import store
from forven.gauntlet.definition import ordered_steps
from forven.gauntlet.queries import CANDIDATE_SQL, NO_APPROVAL_SQL
from forven.research_missions import experiments
from forven.research_missions.experiment_inputs import MARKET, TIMEFRAME
from forven.research_missions.models import Blocked, MissionError
from forven.strategies.candidate_checks import CREATION_TASK_TYPES
from forven.strategies.execution_contract import parameter_identity
from forven.strategies.identity import source_identity


@dataclass(frozen=True)
class _Candidate:
    digest: str
    origin: str
    observed_end: datetime
    created_at: str
    task_key: int


def _pending(conn: sqlite3.Connection, strategy_id: str) -> None:
    """An independent workflow that has already observed results cannot acquire new provenance."""
    rows = conn.execute(
        "SELECT id,status,current_step_key,error_json FROM gauntlet_workflows WHERE strategy_id=?", (strategy_id,),
    ).fetchall()
    if not rows:
        return
    steps = conn.execute(
        """SELECT step_key,status FROM gauntlet_steps WHERE workflow_id=? AND attempt_count=0
           AND error_json IS NULL AND started_at IS NULL AND completed_at IS NULL AND result_id IS NULL
           AND input_json='{}' AND output_json='{}'
           ORDER BY order_index""", (rows[0]["id"],),
    )
    expected = [(step.step_key, "pending" if i else "queued") for i, step in enumerate(ordered_steps())]
    if (len(rows) != 1 or rows[0]["status"] != "pending" or rows[0]["current_step_key"] != "quick_screen"
            or rows[0]["error_json"] or [tuple(step) for step in steps] != expected
            or conn.execute("SELECT 1 FROM gauntlet_events WHERE workflow_id=? AND event_type<>'workflow_created'",
                            (rows[0]["id"],)).fetchone()):
        raise Blocked("candidate_hold", "Independent validation has already started or needs review.")


def _binding(conn: sqlite3.Connection, strategy_id: str) -> _Candidate:
    """Read the immutable registration link and exact rule without loading or running user code."""
    unavailable = Blocked(
        "candidate_hold", "Choose an existing developer-registered Quick Screen candidate matching the filtered rule.",
    )
    if not isinstance(strategy_id, str) or not re.fullmatch(r"S[0-9]{5,16}", strategy_id):
        raise unavailable
    row = conn.execute(
        f"""SELECT s.id,s.type,s.runtime_type,s.params,s.symbol,s.timeframe,s.stage_changed_at,s.created_at,
                   s.owner,s.hypothesis_id,s.origin_task_id,s.origin_agent_id,s.updated_at,s.source,
                   h.created_at AS idea_created,h.updated_at AS idea_updated,
                   t.id AS task_key,t.created_at AS task_created,t.type AS task_type
            FROM strategies s
            JOIN agent_tasks t ON t.display_id=s.origin_task_id AND t.agent_id=s.origin_agent_id AND t.strategy_id=s.id
            JOIN hypotheses h ON h.id=s.hypothesis_id AND h.archived_at IS NULL AND h.deleted_at IS NULL
            WHERE s.id=? AND s.stage='quick_screen' AND s.status='quick_screen' AND {CANDIDATE_SQL} AND {NO_APPROVAL_SQL}
              AND s.type='rule_engine' AND s.runtime_type='rule_engine' AND s.sandbox_only=0 AND COALESCE(s.source_ref,'')=''
              AND t.status IN ('completed','done') AND t.dismissed_at IS NULL AND t.retry_at IS NULL
              AND (t.agent_id=? OR EXISTS (SELECT 1 FROM agents a WHERE a.id=t.agent_id AND a.role='strategy-developer'))
              AND NOT EXISTS (SELECT 1 FROM research_handoffs h WHERE h.strategy_id=s.id
                              AND h.origin_task_key=t.id AND h.origin_task_created_at=t.created_at)""",
        (strategy_id, strategy_creation.CREATION_AGENT_ID),
    ).fetchone()
    if (not row or not row["created_at"] or not row["task_created"] or row["task_type"] not in CREATION_TASK_TYPES
            or canonical_market_symbol(row["symbol"]) != MARKET or row["timeframe"] != TIMEFRAME):
        raise unavailable
    origin, key = row["origin_task_id"], row["task_key"]
    if (not origin or origin.isdecimal() or strategy_creation._creation_task(conn, origin) is None
            or agent_task_is_mission(conn, key) or agent_task_is_mission(conn, origin)
            or task_approval_blocks_resume(conn, key, origin) or tool_outcome_unknown(conn, key)
            or unresolved_agent_call(conn, key)):
        raise unavailable
    _pending(conn, strategy_id)
    try:
        params = json.loads(row["params"])
        if not isinstance(params, dict) or params.pop("_asset", "BTC") not in {"BTC", MARKET}:
            raise unavailable
        proposed, _ = experiments._rules()
        # No hidden direction, sizing or risk overrides. Compare exact JSON in
        # addition to the engine's canonical parameter and source identities.
        if experiments.plan_digest(params) != experiments.plan_digest(proposed):
            raise unavailable
        built_in = experiments._identity()
        loaded = source_identity("rule_engine")
        if loaded and loaded != built_in:
            raise unavailable
        with kv_read_scope(connection=conn):
            observed = strategy_creation.observed_selection_end(origin)
        if observed is None:
            raise Blocked("candidate_hold", "The developer's original selection cutoff is missing.")
        digest = experiments.plan_digest({
            "candidate": dict(row), "observed_end": observed.isoformat(),
            "parameters": parameter_identity("rule_engine", params), "code": built_in,
        })
    except (ValueError, TypeError, RecursionError) as exc:
        raise unavailable from exc
    return _Candidate(digest, origin, observed, row["created_at"], key)


def registration(conn: sqlite3.Connection, strategy_id: str) -> tuple[str, int]:
    """An operator-facing S-number can recur after a reset. The original task key cannot."""
    candidate = _binding(conn, strategy_id)
    return candidate.digest, candidate.task_key


def resolve(conn: sqlite3.Connection, strategy_id: str) -> str:
    """Bind operator intent to one existing registration. No strategy or workflow writes."""
    return _binding(conn, strategy_id).digest


def validate(conn: sqlite3.Connection, strategy_id: str, identity: str, plan: dict) -> str:
    """Check both at declaration and under the canonical queue's writer."""
    candidate = _binding(conn, strategy_id)
    proposed, _ = experiments._rules()
    try:
        cutoff = datetime.fromisoformat(plan["cutoff"])
        if (identity == candidate.digest and plan["source"] == "local" and plan["scope"] == "selection_only"
                and plan["market"] == MARKET and plan["timeframe"] == TIMEFRAME
                and experiments.plan_digest(plan["params"]) == experiments.plan_digest(proposed)
                and cutoff.tzinfo is not None and candidate.observed_end >= cutoff):
            return candidate.origin
    except (KeyError, TypeError, ValueError):
        pass
    raise Blocked("candidate_changed", "The registered candidate or its permitted selection period no longer matches.")


def submit(
    strategy_id: str, *, on_accept: Callable[[sqlite3.Connection, dict, dict], None],
) -> dict:
    """Use the normal queue and commit the operator receipt and prior research boundary together."""
    with get_db() as conn:
        conn.execute("BEGIN")
        requested = _binding(conn, strategy_id)

    def accept(writer: sqlite3.Connection, workflow: dict, report: dict) -> None:
        with kv_read_scope(connection=writer):
            if (not writer.in_transaction or workflow["strategy_id"] != strategy_id
                    or _binding(writer, strategy_id) != requested or report.get("strategy_id") != strategy_id
                    or report.get("ok") is not True or report.get("stage") != "quick_screen"
                    or report.get("pending_approval") or report.get("failed_gates")):
                raise Blocked("candidate_changed", "Refresh this candidate and its gate report.")
            # Preserve the existing developer search if the task is pruned.
            prior = strategy_creation.discovery_provenance(requested.origin, strategy_id=strategy_id)
            gate = {k: report.get(k) for k in ("ok", "strategy_id", "stage", "status", "generated_at")}
            on_accept(writer, workflow, gate)
            if not writer.execute(
                "SELECT 1 FROM research_handoffs WHERE workflow_id=? AND strategy_id=? AND origin_task_id=?",
                (workflow["id"], strategy_id, requested.origin),
            ).fetchone():
                raise Blocked("handoff_incomplete", "The operator handoff could not be recorded.")
            store._insert_event(
                writer, workflow_id=workflow["id"], event_type="research_handoff",
                message="Operator requested independent validation after a local comparison.",
                payload={"prior_observed_close": requested.observed_end.isoformat(),
                         "strategy_created_at": requested.created_at, "discovery": prior},
            )

    try:
        result = agent_queue.enqueue_candidate(strategy_id, dataset_id=f"{MARKET}-{TIMEFRAME}", on_accept=accept)
    except (Blocked, MissionError):
        raise
    except Exception as exc:
        raise Blocked("handoff_unknown", "Check the recorded workflow before requesting validation again.") from exc
    if not result.get("workflow_id"):
        raise Blocked("candidate_hold", "The canonical queue could not accept this candidate. Review its gate report.")
    return result
