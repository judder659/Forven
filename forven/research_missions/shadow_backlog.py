"""Observe the legacy creation queue on the caller's SQLite snapshot.

A healthy heartbeat, recent primary provider success and an idle developer
are evidence of apparent headroom only. They cannot prove lock ownership,
a future claim, or that admitting more work would improve throughput.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import sqlite3
from typing import Any

from forven.db import TASK_APPROVAL_MATCH_SQL, unresolved_agent_call
from forven.research_contract import get_effective_research_settings
from forven.research_missions import repository as repo
from forven.research_missions import settings_study_replay as replay
from forven.research_missions.models import OPERATOR, SettingsStudy
from forven.strategy_creation import AUTONOMOUS_ORIGIN, CREATION_AGENT_ID, CREATION_TASK_TYPE, creation_settings

# The scheduler admits at most 20 creation tasks. Never infer spare room
# from a partial page. Historical scans also have explicit row ceilings.
_MAX_WAITING = 20
_HISTORY = 4096


def _kv(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute(
        "SELECT CASE WHEN length(CAST(value AS BLOB))<=262144 THEN value END FROM kv WHERE key=?", (key,),
    ).fetchone()
    if row is None:
        return default
    if row[0] is None:
        raise ValueError
    return json.loads(row[0]) if isinstance(row[0], str) else row[0]


def _utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError
    return parsed.astimezone(timezone.utc)


def _age(now: datetime, value: str) -> float:
    elapsed = (now - _utc(value)).total_seconds()
    if elapsed < 0:
        raise ValueError
    return elapsed


def _natural(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def _limits(conn: sqlite3.Connection, now: datetime, daily: int, registrations: int) -> str | None:
    """Mirror the UTC creation and registration caps without reading another profile."""
    if not daily:
        return "queue_paused"
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    # Include yesterday for offset timestamps. Bound JSON inspection as well
    # as the number of source rows. A truncated scan cannot establish room.
    total, created, oversized = conn.execute("""
        SELECT count(*), sum(CASE WHEN type=? AND datetime(created_at)>=datetime(?)
                   AND length(CAST(input_data AS BLOB))<=262144 AND json_valid(input_data)
                   THEN json_extract(input_data,'$.origin_mode')=? ELSE 0 END),
               max(type=? AND length(CAST(input_data AS BLOB))>262144)
        FROM (SELECT type,created_at,input_data FROM agent_tasks WHERE created_at>=?
              ORDER BY created_at DESC LIMIT ?)
    """, (CREATION_TASK_TYPE, midnight.isoformat(), AUTONOMOUS_ORIGIN, CREATION_TASK_TYPE,
          (midnight - timedelta(days=1)).date().isoformat(), _HISTORY + 1)).fetchone()
    if total > _HISTORY or oversized:
        return "queue_unverified"
    if (created or 0) >= daily:
        return "queue_paused"
    if registrations:
        total, used = conn.execute("""
            SELECT count(*), sum(origin_task_id IS NOT NULL AND trim(origin_task_id)<>''
                   AND created_at>=? AND NOT (lower(coalesce(stage,''))='archived'
                   AND lower(coalesce(status_reason,'')) LIKE 'untestable:%'))
            FROM (SELECT origin_task_id,created_at,stage,status_reason FROM strategies
                  ORDER BY rowid DESC LIMIT ?)
        """, (midnight.isoformat(), _HISTORY + 1)).fetchone()
        if total > _HISTORY:
            return "queue_unverified"
        if (used or 0) >= registrations:
            return "queue_paused"
    return None


def _service(conn: sqlite3.Connection, now: datetime, revision: dict, running: int) -> str | None:
    job = conn.execute("""
        SELECT enabled,schedule_expr,substr(last_run_at,1,64),substr(next_run_at,1,64),
               last_status='ok',running_since IS NOT NULL,last_error IS NOT NULL,payload
        FROM scheduler_jobs WHERE id='forven-strategy-creation' AND schedule_type='interval'
            AND command='strategy-creation' AND length(schedule_expr)<=10 AND length(CAST(payload AS BLOB))<=4096
    """).fetchone()
    if not job or job[0] != 1 or json.loads(job[7]).get("kind") != "strategy_creation":
        return "queue_unavailable"
    interval = revision["interval_ms"] = int(job[1])
    if job[5]:
        return "queue_busy"
    errors = _kv(conn, "scheduler:consecutive_errors")
    if not job[4] or job[6] or type(errors) not in (int, str) or errors not in ("0", 0):
        return "queue_unavailable"
    if (interval <= 0 or _age(now, job[2]) > min(3600, interval / 1000 + 120)
            or _utc(job[3]) <= now or _age(now, _kv(conn, "scheduler:last_successful_tick")) > 120):
        return "queue_unverified"

    # The headless worker defers to the bot. Don't use the API heartbeat
    # as capacity evidence when another process might own the queue.
    bot = _kv(conn, "bot:task_worker:last_seen")
    if bot is not None and _age(now, bot["updated_at"]) <= 120:
        return "queue_unverified"
    worker = _kv(conn, "api:task_worker:last_seen:agent")
    if not worker or worker.get("error"):
        return "queue_unavailable"
    slots = revision["host_slots"] = _natural(worker["concurrency"])
    active = _natural(worker["active_agent_tasks"])
    if (worker["loop"] != "agent" or not _natural(worker["pid"]) or not slots
            or _age(now, worker["updated_at"]) > 120):
        return "queue_unverified"
    if max(active, running) >= slots:
        return "queue_busy"
    if running != active:
        return "queue_unverified"

    agent = conn.execute("""
        SELECT enabled,model,model_id FROM agents WHERE id=? AND length(model)<=128 AND length(model_id)<=256
    """, (CREATION_AGENT_ID,)).fetchone()
    if not agent or agent[0] != 1:
        return "queue_unavailable"
    # Explicit pairs only. Resolving an absent route could consult a different
    # profile. Never look up credentials, attempt a fallback or probe a model.
    if not all(isinstance(value, str) and value.strip() for value in agent[1:]):
        return "queue_unverified"
    from forven.ai import normalize_provider_and_model

    provider, model = normalize_provider_and_model(agent[1], agent[2])
    revision["route"] = [provider, model]
    pause = _kv(conn, f"forven:provider-paused-until:{provider}", 0)
    if type(pause) not in (int, float) or not math.isfinite(pause):
        return "queue_unverified"
    if pause > now.timestamp():
        return "queue_unavailable"
    health = _kv(conn, "forven:provider-health-runtime", {}).get(provider)
    if not health or health.get("state") != "ok" or health.get("kind") != "ok" or health.get("fallback_to"):
        return "queue_unavailable"
    last = health["last_ok_at"]
    if (health["provider"] != provider or _natural(health["fail_streak"]) or type(last) not in (float, int)
            or last != health["last_event_at"] or not 0 <= now.timestamp() - last <= 300):
        return "queue_unverified"
    return None


def _match(conn: sqlite3.Connection, now: datetime, revision: dict, waiting: int) -> str:
    # Compare only the settings the sealed replay actually models. A study
    # header is a reason to inspect prior work, never a trusted finding.
    study = SettingsStudy()
    if (revision["creation"] != {"daily_budget": replay.DAILY, "max_in_flight": study.baseline,
                                 "outside_idea_share_pct": 0}
            or waiting != study.baseline or revision["host_slots"] != replay.HOST_SLOTS
            or revision["interval_ms"] != replay.TICK_MIN * 60_000):
        return "queue_gap"
    rows = conn.execute("""
        SELECT s.subject, s.study_json=?, m.state, m.updated_at,
               EXISTS(SELECT 1 FROM research_experiments x WHERE x.mission_id=s.mission_id
                      AND x.state='closed' AND x.consumed_at IS NOT NULL AND x.report_json IS NOT NULL
                      AND datetime(x.consumed_at)<=datetime(?))
        FROM (SELECT subject,study_json,mission_id FROM research_studies ORDER BY rowid DESC LIMIT ?) s
        LEFT JOIN research_missions m ON m.id=s.mission_id AND m.owner=? AND m.origin='operator' AND m.source='synthetic'
    """, (repo.encode(study.model_dump()), now.isoformat(), _HISTORY + 1, OPERATOR))
    for index, (subject, matches, state, stamp, reported) in enumerate(rows):
        if index == _HISTORY:
            return "queue_unverified"
        if subject != "setting":
            continue
        if not matches or not state or _utc(stamp) > now:
            return "queue_unverified"
        if state == "completed":
            return "queue_prior" if reported else "queue_unverified"
        if state not in ("cancelled", "expired", "failed"):
            return "queue_busy"
    return "queue_replay"


def _configuration(conn: sqlite3.Connection) -> dict:
    raw = _kv(conn, "forven:settings", {})
    if not isinstance(raw, dict):
        raise ValueError
    settings = get_effective_research_settings(raw)
    for field in ("strategy_creation_daily_budget", "strategy_creation_max_in_flight", "outside_idea_share_pct"):
        _natural(settings[field])
    return {"creation": creation_settings(raw), "registrations": _natural(settings["agent_registration_daily_cap"])}


def baseline(conn: sqlite3.Connection) -> str | None:
    """Bind the effective queue configuration without binding transient busy counts to a lease."""
    from forven.ai import normalize_provider_and_model

    try:
        config = _configuration(conn)
        job = conn.execute("""
            SELECT schedule_expr FROM scheduler_jobs WHERE id='forven-strategy-creation'
              AND enabled=1 AND schedule_type='interval' AND command='strategy-creation'
              AND length(schedule_expr)<=10 AND json_valid(payload)
              AND json_extract(payload,'$.kind')='strategy_creation'
        """).fetchone()
        agent = conn.execute("SELECT model,model_id FROM agents WHERE id=? AND enabled=1",
                             (CREATION_AGENT_ID,)).fetchone()
        if not job or not agent or not all(isinstance(v, str) and v.strip() for v in agent):
            return None
        worker = _kv(conn, "api:task_worker:last_seen:agent")
        config.update(interval_ms=int(job[0]), host_slots=_natural(worker["concurrency"]),
                      route=normalize_provider_and_model(*agent))
        return repo.digest(config)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def _assess(conn: sqlite3.Connection, now: datetime, rows: list, revision: dict) -> str:
    revision.update(_configuration(conn))
    creation, registrations = revision["creation"], revision["registrations"]
    state = _kv(conn, "system_state", {})
    if (state.get("system_mode") != "auto" or state.get("paused") is not False
            or state.get("generation_paused") is not False):
        return "queue_paused"
    if len(rows) > _MAX_WAITING or len(rows) > creation["max_in_flight"]:
        return "queue_unverified"
    for task_id, created, held, autonomous in rows:
        if not autonomous or _age(now, created) > 3600 or _utc(created).date() != now.date():
            return "queue_unverified"
        if held:
            return "queue_busy"
        if unresolved_agent_call(conn, task_id):
            return "queue_paused"

    # Other developer work, shared creation slots and active mission
    # reservations make this a different queue from the single-owner tape.
    ids = repo.encode([row[0] for row in rows])
    total, running, occupied = conn.execute("""
        SELECT count(*), sum(status='running'),
               max((agent_id=? OR type=?) AND id NOT IN (SELECT value FROM json_each(?))
                   AND NOT EXISTS (SELECT 1 FROM research_attempts WHERE task_id=t.id))
        FROM (SELECT id,agent_id,type,status FROM agent_tasks WHERE status IN ('pending','running') LIMIT 257) t
    """, (CREATION_AGENT_ID, CREATION_TASK_TYPE, ids)).fetchone()
    if total > 256:
        return "queue_unverified"
    if occupied or conn.execute("""
        SELECT 1 FROM research_attempts WHERE status IN ('queued','running','stopping')
          AND NOT (step='review' AND experiment_id IS NULL) LIMIT 1
    """).fetchone():
        return "queue_busy"
    # A task may be back in pending state while its decision is outstanding.
    # Conservatively leave any related approval history to the claim path.
    if conn.execute("SELECT 1 FROM approvals LIMIT 1 OFFSET ?", (_HISTORY,)).fetchone():
        return "queue_unverified"
    if conn.execute(f"""
        SELECT 1 FROM approvals JOIN agent_tasks t ON t.id IN (SELECT value FROM json_each(?))
        WHERE {TASK_APPROVAL_MATCH_SQL} LIMIT 1
    """, (ids,)).fetchone():
        return "queue_paused"
    return (_limits(conn, now, creation["daily_budget"], registrations)
            or _service(conn, now, revision, running)
            or _match(conn, now, revision, len(rows)))


def _waiting(conn: sqlite3.Connection) -> list:
    return conn.execute("""
        SELECT t.id, substr(t.created_at,1,64),
               t.retry_at IS NOT NULL OR t.started_at IS NOT NULL OR t.error IS NOT NULL
                  OR t.retry_count>0 OR t.completed_at IS NOT NULL OR t.strategy_id IS NOT NULL,
               CASE WHEN length(CAST(t.input_data AS BLOB))<=262144 AND json_valid(t.input_data)
                    THEN json_extract(t.input_data,'$.origin_mode')=? END
        FROM agent_tasks t WHERE t.agent_id=? AND t.type=? AND t.status='pending'
            AND t.source='system' AND t.dismissed_at IS NULL
            AND NOT EXISTS (SELECT 1 FROM research_attempts WHERE task_id=t.id)
        ORDER BY t.id LIMIT ?
    """, (AUTONOMOUS_ORIGIN, CREATION_AGENT_ID, CREATION_TASK_TYPE, _MAX_WAITING + 1)).fetchall()


def _grant_revision(conn: sqlite3.Connection) -> int:
    # Changing or reissuing a grant starts a new confirmation interval,
    # including when two grants share the same timestamp.
    return conn.execute("SELECT coalesce(max(version),0) FROM research_policy_versions").fetchone()[0]


def sample(conn: sqlite3.Connection, now: str) -> dict | None:
    """Return one private, coalescible observation or None for no waiting work."""
    rows = _waiting(conn)
    if not rows:
        return None
    # Anchor to the same waiting task across samples. Changes in queue depth,
    # heartbeat timestamps and cumulative counters do not create new issues.
    revision = {"oldest": rows[0][0]}
    try:
        code = _assess(conn, _utc(now), rows, revision)
        if code == "queue_replay":
            revision["policy_version"] = _grant_revision(conn)
            revision["pair"] = [(r[0], r[1]) for r in rows]
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        code = "queue_unverified"
    return {"key": "creation", "version": 1, "code": code, "fingerprint": repo.digest([code, revision])}


def confirmed_at(conn: sqlite3.Connection, signal: sqlite3.Row) -> str:
    observed = conn.execute(
        "SELECT last_at FROM research_shadow_seen WHERE subject='creation' AND sequence=?", (signal["sequence"],),
    ).fetchone()
    if not observed:
        raise ValueError("No continuous queue confirmation")
    return observed[0]


def replay_ready(conn: sqlite3.Connection, now: str, signal: sqlite3.Row) -> bool:
    """Two waiting tasks prove the original signal but fill both slots.

    Allow the offline test only while one of those same tasks still waits and
    the other finished cleanly after confirmation. Reconstruct the original
    configuration fingerprint and recheck today's service, limits and history.
    """
    from forven.db import tool_outcome_unknown
    from forven.research_missions.shadow_signals import MAX_GAP

    try:
        at, confirmed = _utc(now), _utc(confirmed_at(conn, signal))
        if confirmed < _utc(signal["created_at"]) or conn.execute(
            "SELECT 1 FROM research_shadow_signals WHERE subject='creation' AND sequence>?", (signal["sequence"],),
        ).fetchone():
            return False
        if not timedelta(0) <= at - confirmed < MAX_GAP:
            return False
        waiting = _waiting(conn)
        if len(waiting) != 1:
            return False
        revision = {}
        if _assess(conn, at, waiting, revision) != "queue_gap" or _match(conn, at, revision, 2) != "queue_replay":
            return False
        recent = conn.execute("""
            SELECT id,created_at,completed_at FROM agent_tasks
            WHERE type=? AND agent_id=? AND source='system' AND status IN ('done','completed')
                AND completed_at>=? AND error IS NULL AND dismissed_at IS NULL AND json_valid(input_data)
                AND CASE WHEN json_valid(input_data) THEN json_extract(input_data,'$.origin_mode')=? END
            ORDER BY completed_at DESC LIMIT 2
        """, (CREATION_TASK_TYPE, CREATION_AGENT_ID, signal["created_at"], AUTONOMOUS_ORIGIN)).fetchall()
        if len(recent) != 1:
            return False
        task, created, completed = recent[0]
        if (not confirmed <= _utc(completed) <= at or unresolved_agent_call(conn, task)
                or tool_outcome_unknown(conn, task)):
            return False
        pair = sorted([(waiting[0][0], waiting[0][1]), (task, created)])
        revision.update(oldest=pair[0][0], pair=pair, policy_version=_grant_revision(conn))
        return repo.digest(["queue_replay", revision]) == signal["fingerprint"]
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return False
