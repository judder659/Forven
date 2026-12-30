"""Local references can explain why an idea arose. They never count as outcome measurements."""

from __future__ import annotations

from datetime import datetime, timezone
import re
import sqlite3

from forven.db import kv_read_scope
from forven.research_contract import build_research_contract, get_effective_research_settings
from forven.research_missions import repository as repo
from forven.research_missions.models import Blocked

# Do not project URLs (which may carry account parameters), cached pages,
# free-text claims, private notes, or any other hypothesis's artifacts.
_TYPES = {"reddit", "youtube", "podcast", "blog", "github", "forum", "book", "paper"}


def registration_digest(conn: sqlite3.Connection, strategy_id: str) -> str:
    """Bind the rule and its origin without requiring the subsequent validation stage to stand still."""
    row = conn.execute(
        """SELECT s.id,s.created_at,s.type,s.runtime_type,s.params,s.symbol,s.timeframe,s.sandbox_only,
                  s.source,s.source_ref,s.hypothesis_id,s.origin_agent_id,s.origin_task_id,
                  t.id AS task_key,t.created_at AS task_created,t.type AS task_type,
                  h.created_at AS hypothesis_created,h.lane,h.source_type
           FROM strategies s JOIN agent_tasks t ON t.display_id=s.origin_task_id AND t.strategy_id=s.id
             AND t.agent_id=s.origin_agent_id JOIN hypotheses h ON h.id=s.hypothesis_id WHERE s.id=?""",
        (strategy_id,),
    ).fetchone()
    if not row:
        raise Blocked("candidate_changed", "The registered rule or its origin is unavailable.")
    return repo.digest(dict(row))


def for_candidate(conn: sqlite3.Connection, strategy_id: str) -> list[dict]:
    """Pin the candidate's already recorded public-source leads under the effective research contract."""
    invalid = Blocked("source_changed", "Review the source records and research permissions for this candidate.")
    candidate = conn.execute(
        """SELECT h.id,h.lane FROM strategies s JOIN hypotheses h ON h.id=s.hypothesis_id
           WHERE s.id=? AND h.deleted_at IS NULL AND h.archived_at IS NULL""", (strategy_id,),
    ).fetchone()
    if not candidate:
        raise invalid
    if candidate["lane"] != "benchmarking":
        return []
    try:
        with kv_read_scope(connection=conn):
            settings = get_effective_research_settings()
        contract = build_research_contract(lane=candidate["lane"], settings=settings, available_datasets=[])
        if not contract.external_sources_allowed or settings.get("external_benchmarking_enabled") is not True:
            raise invalid
        allowed = _TYPES.intersection(contract.allowed_external_source_types)
        rows = conn.execute(
            """SELECT id,source_type,created_at,cached_content_hash,cached_at,source_ref,claimed_edge,caveats,
                      implementation_summary,adaptation_notes
               FROM hypothesis_artifacts WHERE hypothesis_id=? ORDER BY created_at,id LIMIT 33""", (candidate["id"],),
        ).fetchall()
        if not rows or len(rows) > 32:
            raise invalid
        result = []
        for row in rows:
            kind = row["source_type"]
            if (kind not in allowed or settings["research_sources"].get(kind, {}).get("enabled", True) is not True
                    or not re.fullmatch("HAT-[0-9a-f]{12}", row["id"])):
                raise invalid
            captured = datetime.fromisoformat(row["created_at"])
            if not captured.tzinfo:
                raise invalid
            result.append({
                "reference": row["id"], "source_type": kind,
                "recorded_at": captured.astimezone(timezone.utc).isoformat(), "revision": repo.digest(dict(row)),
                "has_caveats": bool(row["caveats"]), "use": "context_only",
            })
        return result
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError) as exc:
        raise invalid from exc


def verify(conn: sqlite3.Connection, mission: sqlite3.Row, plan: dict) -> None:
    if mission["schema_version"] != 2 or not mission["strategy_id"]:
        if "registered_sources" in plan or "registration_digest" in plan:
            raise Blocked("source_changed", "These sources have no authorized strategy registration.")
    elif plan.get("registration_digest") != registration_digest(conn, mission["strategy_id"]):
        raise Blocked("candidate_changed", "The registered rule or its origin changed. Review a new comparison.")
    elif repo.encode(plan.get("registered_sources")) != repo.encode(for_candidate(conn, mission["strategy_id"])):
        raise Blocked("source_changed", "The original source references or their permissions changed.")
