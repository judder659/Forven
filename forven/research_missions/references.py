"""Local references can explain why an idea arose. They never count as outcome measurements."""

from __future__ import annotations

from datetime import datetime, timezone
import re
import sqlite3

from forven.db import kv_read_scope
from forven.research_contract import build_research_contract, get_effective_research_settings
from forven.research_missions import policy, repository as repo
from forven.research_missions.models import Blocked

# Do not project URLs (which may carry account parameters), cached pages,
# free-text claims, private notes, or any other hypothesis's artifacts.
_TYPES = {"reddit", "youtube", "podcast", "blog", "github", "forum", "book", "paper"}
INTERNAL = frozenset({
    "agent_original", "operator_seed", "memory_derived", "post_mortem_inversion",
    "agent_ideation", "research_experiment", "ideation", "agent_task", "internal_research",
})
_BENCHMARK = {"public_benchmark", "benchmark", "benchmarking"}


def benchmark_origin(origin: str, allowed: frozenset[str]) -> bool:
    return origin in INTERNAL or origin in allowed or origin in _BENCHMARK


def utc_time(value: str | None) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value or "")
        if moment.tzinfo is not None:
            return moment.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def allowed_sources(settings: dict) -> frozenset[str]:
    """The effective settings already include defaults for absent keys.

    Refuse malformed overrides before the generic contract can default them.
    """
    types = settings.get("allowed_external_source_types")
    enabled = settings.get("research_sources")
    if (settings.get("external_benchmarking_enabled") is not True or not isinstance(enabled, dict)
            or not isinstance(types, list) or any(not isinstance(t, str) or t not in _TYPES for t in types)):
        return frozenset()
    contract = build_research_contract(lane="benchmarking", settings=settings, available_datasets=[])
    if not contract.external_sources_allowed:
        return frozenset()
    return frozenset(
        key for key in _TYPES.intersection(contract.allowed_external_source_types)
        if isinstance(enabled.get(key, {}), dict) and enabled.get(key, {}).get("enabled", True) is True
    )


def artifact_time(row: sqlite3.Row, allowed: frozenset[str], until: datetime) -> datetime | None:
    """A missing cache needs no timestamp. A cached source must already have been available."""
    if (row["source_type"] not in allowed or not re.fullmatch(r"HAT-[a-f0-9]{12}", row["id"] or "")
            or not isinstance(row["source_ref"], str) or not row["source_ref"].strip()):
        return None
    created = utc_time(row["created_at"])
    if not created or created > until:
        return None
    if row["cached_at"] is not None or row["cached_content_hash"] is not None:
        cached = utc_time(row["cached_at"])
        if not cached or cached > until:
            return None
    return created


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


def for_candidate(conn: sqlite3.Connection, strategy_id: str, *, as_of: str | None = None) -> list[dict]:
    """Pin the candidate's already recorded public-source leads under the effective research contract."""
    invalid = Blocked("source_changed", "Review the source records and research permissions for this candidate.")
    candidate = conn.execute(
        """SELECT h.id,h.lane,h.source_type FROM strategies s JOIN hypotheses h ON h.id=s.hypothesis_id
           WHERE s.id=? AND h.deleted_at IS NULL AND h.archived_at IS NULL""", (strategy_id,),
    ).fetchone()
    if not candidate:
        raise invalid
    if candidate["lane"] != "benchmarking":
        # A legacy internal registration may predate canonical lane names.
        # Never silently drop its external evidence to make it look internal.
        if candidate["source_type"] in _TYPES | _BENCHMARK or conn.execute(
            "SELECT 1 FROM hypothesis_artifacts WHERE hypothesis_id=? LIMIT 1", (candidate["id"],),
        ).fetchone():
            raise invalid
        return []
    try:
        with kv_read_scope(connection=conn):
            settings = get_effective_research_settings()
        allowed = allowed_sources(settings)
        now = utc_time(policy.now())
        cutoff = utc_time(as_of) if as_of is not None else now
        if not now or not cutoff or not allowed or not benchmark_origin(candidate["source_type"], allowed):
            raise invalid
        until = min(now, cutoff)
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
            captured = artifact_time(row, allowed, until)
            if not captured:
                raise invalid
            result.append({
                "reference": row["id"], "source_type": kind,
                "recorded_at": captured.isoformat(), "revision": repo.digest(dict(row)),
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
    else:
        sources = for_candidate(conn, mission["strategy_id"], as_of=plan["as_of"])
        if repo.encode(plan.get("registered_sources")) != repo.encode(sources):
            raise Blocked("source_changed", "The original source references or their permissions changed.")
