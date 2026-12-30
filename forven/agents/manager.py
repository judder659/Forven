"""Agent team manager — create, edit, delete, and inspect agents."""

import json
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from forven.config import LEGACY_WORKSPACE_DIR, WORKSPACE_DIR
from forven.ai import normalize_provider_and_model
from forven.db import agent_is_retired, ensure_db_initialized, get_agents, get_db, get_db_immediate, normalize_agent_visibility
from forven.roster import (
    DEPRECATED_AGENT_IDS, LEGACY_AGENT_ALIASES, LIVE_AGENTS, RETIRED_OWNER_SUCCESSORS, SCOPED_AGENTS,
    is_experiment_review, retired_builtin_identity,
)
from forven.workspace import read_workspace, write_workspace

log = logging.getLogger("forven.agents.manager")

# Per-agent identity files. Each sub-agent gets its own copy of SOUL.md and
# AGENTS.md (seeded from the shipped templates, lightly personalized) plus a
# bespoke ROLE.md. A single GLOBAL IDENTITY.md (mission/risk) is shared by all
# and is intentionally NOT made per-agent.
_TEMPLATE_DIR = Path(__file__).resolve().parent.parent.parent / "templates" / "workspace"


def _render_role_md(name: str, role: str, instructions: str | None) -> str:
    """Build the per-agent ROLE.md from its concise role and full instructions."""
    role_content = f"# {name}\n\n{role}\n"
    if instructions:
        role_content += f"\n## Instructions\n\n{instructions}\n"
    return role_content


def _load_template(filename: str) -> str:
    """Read a shipped workspace template (SOUL.md / AGENTS.md).

    Falls back to whatever the workspace currently has for that file (the
    global copy seeded by init_workspace) and finally to a minimal stub, so a
    missing template never blocks agent seeding.
    """
    src = _TEMPLATE_DIR / filename
    try:
        if src.exists():
            text = src.read_text(encoding="utf-8", errors="replace")
            if text.strip():
                return text
    except OSError:
        pass
    # Fall back to the global workspace copy if the template is unavailable.
    global_copy = read_workspace(filename, optional=True)
    if global_copy and global_copy.strip():
        return global_copy
    return f"# {filename.replace('.md', '')}\n"


def _render_soul_md(name: str, role: str) -> str:
    """Personalize the shipped SOUL template with a per-agent header."""
    base = _load_template("SOUL.md")
    header = (
        f"# {name} — Identity\n\n"
        f"You are **{name}**, part of Forven. Your responsibility: {role}\n\n"
        "Your ROLE.md defines the detailed mandate. The shared principles follow.\n\n---\n\n"
    )
    return header + base


def _render_agents_md(name: str, role: str) -> str:
    """Personalize the shipped AGENTS template with a per-agent header."""
    base = _load_template("AGENTS.md")
    header = (
        f"# {name} — Workspace Guide\n\n"
        f"This is **{name}**'s workspace ({role}). The shared operating guide follows.\n\n---\n\n"
    )
    return header + base


def _has_nonempty_workspace_file(rel_path: str) -> bool:
    """True when ``rel_path`` already exists with non-empty content in any
    workspace root. Used so self-heal never overwrites real content."""
    existing = read_workspace(rel_path, optional=True)
    return bool(existing and existing.strip())


def ensure_agent_identity_files(
    agent_id: str,
    name: str,
    role: str,
    instructions: str | None = None,
) -> list[str]:
    """Idempotently (re)create any MISSING per-agent identity files.

    Writes ``agents/<id>/SOUL.md``, ``agents/<id>/AGENTS.md``, and
    ``agents/<id>/ROLE.md`` only when they are absent or empty — never
    overwrites existing non-empty content. Returns the list of relative paths
    that were written. Safe to call on every startup and from create_agent.
    """
    agent_id = str(agent_id or "").strip()
    if not agent_id or is_experiment_review(agent_id):
        return []

    agent_dir = WORKSPACE_DIR / "agents" / agent_id
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "memory").mkdir(exist_ok=True)
    (agent_dir / "outputs").mkdir(exist_ok=True)

    written: list[str] = []
    plan = (
        ("SOUL.md", lambda: _render_soul_md(name, role)),
        ("AGENTS.md", lambda: _render_agents_md(name, role)),
        ("ROLE.md", lambda: _render_role_md(name, role, instructions)),
    )
    for filename, renderer in plan:
        rel = f"agents/{agent_id}/{filename}"
        if _has_nonempty_workspace_file(rel):
            continue
        write_workspace(rel, renderer())
        written.append(rel)

    if written:
        log.info("Seeded per-agent identity files for %s: %s", agent_id, written)
    return written


class RetiredAgent(ValueError):
    """An old agent identity cannot be made active by changing its metadata."""


def _expire_task_approvals(
    conn: sqlite3.Connection, agent_id: str, now: str, *, execution_only: bool = False,
) -> int:
    """Close only undecided task requests while their original rows are still available."""
    return conn.execute(
        """UPDATE approvals SET status='expired', error=?, decided_at=?, updated_at=?
           WHERE status IN ('pending','pending_approval','in_progress')
             AND (target_type='task' OR approval_type='task_approval')
             AND EXISTS (
               SELECT 1 FROM agent_tasks t WHERE t.agent_id=?
                 AND (?=0 OR LOWER(TRIM(t.type))='execution')
                 AND (approvals.target_id=t.id OR approvals.target_id=t.display_id
                   OR CASE WHEN json_valid(approvals.payload) THEN
                     json_extract(approvals.payload,'$.task_id')=t.id
                     OR json_extract(approvals.payload,'$.task_display_id')=t.display_id END)
             )""",
        ("The original task or owner was retired.", now, now, agent_id, int(execution_only)),
    ).rowcount


def _retire_builtin_agents(conn: sqlite3.Connection, now: str) -> list[str]:
    """Keep old tasks, credentials and documents. Cancel only unfinished work."""
    retired: list[str] = []
    for agent_id in sorted(DEPRECATED_AGENT_IDS):
        builtin = agent_is_retired(conn, agent_id)
        if not builtin and agent_id != "execution-trader":
            continue
        disabled = moved = 0
        if builtin:
            disabled = conn.execute(
                "UPDATE agents SET enabled=0 WHERE id=? AND enabled<>0", (agent_id,),
            ).rowcount
            moved = conn.execute(
                "UPDATE strategies SET owner=? WHERE owner=?",
                (RETIRED_OWNER_SUCCESSORS.get(agent_id, "brain"), agent_id),
            ).rowcount

        tasks = conn.execute(
            """SELECT id, status, completed_at, error IS NULL AS missing_error FROM agent_tasks
               WHERE agent_id=? AND status IN ('pending','running','interrupted','paused_manual','queued')
                 AND (? OR LOWER(TRIM(type))='execution')""",
            (agent_id, int(builtin)),
        ).fetchall()
        expired = _expire_task_approvals(conn, agent_id, now, execution_only=not builtin)
        if not (disabled or moved or tasks or expired):
            continue
        reason = (
            "Agent retired. Reconcile any pending orders in Live Trades before reassigning research."
            if agent_id == "execution-trader" else "Agent retired. Review this task and choose an active agent."
        )
        for task in tasks:
            # Store only transition metadata in the audit. Original task
            # content, errors, checkpoints and retry dates stay put.
            conn.execute(
                """INSERT INTO task_audit_log (task_id, agent_id, tool_name, input_json, output_summary, created_at)
                   VALUES (?, ?, 'retire_agent_task', ?, ?, ?)""",
                (f"T{task['id']:05d}", agent_id, json.dumps({
                    "previous_status": task["status"], "previous_completed_at": task["completed_at"],
                    "error_added": bool(task["missing_error"]),
                }), reason, now),
            )
            conn.execute(
                """UPDATE agent_tasks SET status='cancelled', completed_at=COALESCE(completed_at,?),
                   error=COALESCE(error,?) WHERE id=?""",
                (now, reason, task["id"]),
            )
        conn.execute(
            "INSERT INTO activity_log (level,source,message,data) VALUES ('info','agents',?,?)",
            (reason, json.dumps({"agent_id": agent_id, "disabled": disabled,
                                 "tasks_cancelled": len(tasks), "owners_moved": moved,
                                 "approvals_expired": expired})),
        )
        retired.append(agent_id)
    return retired


def seed_builtin_agent_rows(defaults: list[dict]) -> tuple[set[str], list[str]]:
    """Refresh only the reviewed mandates and return the IDs present at the start.

    Prepare model defaults before taking SQLite's writer lock. The API workers
    and gateway can then serialize the roster change in one short transaction,
    independently of document creation or model setup.
    """
    now = datetime.now(timezone.utc).isoformat()
    rows = [
        (
            item["agent_id"], item["name"], item["role"],
            *normalize_provider_and_model(item["model"], item.get("model_id")),
            normalize_agent_visibility(item.get("visibility")), item["instructions"], now, now,
        )
        for item in defaults if not is_experiment_review(item["agent_id"])
    ]
    with get_db_immediate() as conn:
        existing = {row["id"] for row in conn.execute("SELECT id FROM agents")}
        conn.executemany(
            """INSERT INTO agents
                   (id, name, role, model, model_id, visibility, instructions, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   role = excluded.role, instructions = excluded.instructions, updated_at = excluded.updated_at
               WHERE agents.role IS NOT excluded.role OR agents.instructions IS NOT excluded.instructions""",
            rows,
        )
        retired = _retire_builtin_agents(conn, now)
    return existing, retired


RESERVED_AGENT_IDS = (
    frozenset(LIVE_AGENTS) | DEPRECATED_AGENT_IDS | frozenset(LEGACY_AGENT_ALIASES) | frozenset(SCOPED_AGENTS)
)


class AgentIdentityError(ValueError):
    """A new identity cannot safely own this ID or its workspace."""


def _validate_new_workspace(agent_id: str) -> None:
    # Check both locations before inserting a row. A linked ROLE.md can
    # supersede the database instructions, including on a secondary root.
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", agent_id)
        or re.fullmatch(r"con|prn|aux|nul|com[1-9]|lpt[1-9]", agent_id, re.IGNORECASE)
    ):
        raise AgentIdentityError("Choose a portable agent ID using letters, numbers, underscores or hyphens.")
    try:
        for workspace in {WORKSPACE_DIR, LEGACY_WORKSPACE_DIR}:
            if not workspace:
                continue
            root = workspace.resolve() / "agents" / agent_id
            for part in (root.parent, root, root / "memory", root / "outputs"):
                if part.resolve() != part or (part.exists() and not part.is_dir()):
                    raise OSError
            for name in ("ROLE.md", "SOUL.md", "AGENTS.md"):
                doc = root / name
                if doc.is_symlink() or (doc.exists() and not doc.is_file()):
                    raise OSError
    except (OSError, RuntimeError):
        raise AgentIdentityError(
            "The agent workspace is linked or unavailable. Check its files or choose a different agent ID."
        ) from None


def create_agent(
    agent_id: str,
    name: str,
    role: str,
    model: str = "openai",
    model_id: str | None = None,
    schedule_type: str | None = None,
    schedule_expr: str | None = None,
    visibility: str = "visible",
    instructions: str | None = None,
) -> dict:
    """Create a new agent."""
    if is_experiment_review(agent_id):
        raise AgentIdentityError("The Skeptic identity is reserved for experiment reviews in Missions.")
    _validate_new_workspace(agent_id)
    ensure_db_initialized()
    now = datetime.now(timezone.utc).isoformat()
    normalized_model, normalized_model_id = normalize_provider_and_model(model, model_id)
    normalized_visibility = normalize_agent_visibility(visibility)

    with get_db_immediate() as conn:
        if conn.execute("SELECT 1 FROM agents WHERE id = ? COLLATE NOCASE", (agent_id,)).fetchone():
            raise AgentIdentityError("This agent ID is already in use. Choose a different ID.")
        conn.execute(
            """INSERT INTO agents
            (id, name, role, model, model_id, schedule_type, schedule_expr, enabled, visibility, instructions, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                agent_id,
                name,
                role,
                normalized_model,
                normalized_model_id,
                schedule_type,
                schedule_expr,
                int(not retired_builtin_identity(agent_id, name, role)),
                normalized_visibility,
                instructions,
                now,
                now,
            ),
        )

    # Create the agent's workspace directory and seed its per-agent identity
    # files (SOUL.md, AGENTS.md, ROLE.md). ensure_agent_identity_files creates
    # the directory tree and only writes files that are missing/empty, so a
    # re-create never clobbers operator-customized content.
    ensure_agent_identity_files(agent_id, name, role, instructions)

    log.info("Created agent: %s (%s)", name, agent_id)
    return {"id": agent_id, "name": name, "role": role, "model": model}


def _has_role_md(agent_id: str) -> bool:
    """Return True when any known role filename exists for the agent."""
    if not agent_id:
        return False
    names = ("ROLE.md", "role.md")
    for workspace_root in (WORKSPACE_DIR, LEGACY_WORKSPACE_DIR):
        if not workspace_root:
            continue
        if not workspace_root.exists():
            continue
        for name in names:
            if (workspace_root / "agents" / agent_id / name).exists():
                return True
    return False


class RetiredAgentToken(ValueError):
    """Per-agent tokens were stored but never consumed by the gateway."""


def agent_without_token(row: dict) -> dict:
    """Return the saved-state flag even when the DB layer already stripped the token."""
    agent = dict(row)
    agent["has_discord_token"] = bool(agent.pop("discord_token", agent.get("has_discord_token")))
    return agent


def update_agent(agent_id: str, **kwargs: object) -> bool:
    """Update agent fields and report whether the requested row was found."""
    allowed = {
        "name",
        "role",
        "model",
        "model_id",
        "schedule_type",
        "schedule_expr",
        "enabled",
        "visibility",
        "instructions",
    }
    if is_experiment_review(agent_id):
        raise RetiredAgent("The Skeptic is managed through Missions and cannot be configured as a worker.")
    if kwargs.get("discord_token") not in (None, ""):
        raise RetiredAgentToken("Agents use the shared Discord bot. Configure it in Settings → Notifications.")
    updates = {k: v for k, v in kwargs.items() if k in allowed and v is not None}
    # Enabling, renaming or resaving an agent must leave legacy credentials intact.
    if kwargs.get("clear_discord_token") is True:
        updates["discord_token"] = None

    if not updates:
        return False

    requested_model = updates.get("model")
    requested_model_id = updates.get("model_id")
    if requested_model is not None or requested_model_id is not None:
        with get_db() as conn:
            existing = conn.execute("SELECT model, model_id FROM agents WHERE id = ?", (agent_id,)).fetchone()
        existing_model = existing["model"] if existing else None
        existing_model_id = existing["model_id"] if existing else None
        normalized_model, normalized_model_id = normalize_provider_and_model(
            requested_model if requested_model is not None else existing_model,
            requested_model_id if requested_model_id is not None else existing_model_id,
        )
        updates["model"] = normalized_model
        updates["model_id"] = normalized_model_id
    if "visibility" in updates:
        updates["visibility"] = normalize_agent_visibility(updates.get("visibility"))

    updates["updated_at"] = datetime.now(timezone.utc).isoformat()
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    values = list(updates.values()) + [agent_id]

    with get_db_immediate() as conn:
        if (updates.get("enabled") or "role" in updates or "name" in updates) and agent_is_retired(conn, agent_id):
            raise RetiredAgent("This agent is retired. Create a new developer in Agents to take over research.")
        if conn.execute(f"UPDATE agents SET {set_clause} WHERE id = ?", values).rowcount != 1:
            return False

    log.info("Updated agent %s: %s", agent_id, list(updates.keys()))
    return True


def delete_agent(agent_id: str) -> None:
    """Delete an agent (keeps workspace files).

    Reassigns any strategies the agent owned to the Brain so no strategy is left
    owned by a now-deleted agent (the Brain always exists and re-delegates by
    stage). The agent's own tasks are removed with it.
    """
    normalized = str(agent_id or "").strip()
    with get_db_immediate() as conn:
        if is_experiment_review(normalized):
            raise RetiredAgent("Keep the Skeptic's review history in Missions.")
        if agent_is_retired(conn, normalized) or (
            normalized.lower() == "execution-trader" and conn.execute(
                "SELECT 1 FROM agent_tasks WHERE agent_id=? AND LOWER(TRIM(type))='execution' LIMIT 1",
                (normalized,),
            ).fetchone()
        ):
            raise RetiredAgent("Keep this agent disabled to preserve historical tasks and order records.")
        if normalized and normalized != "brain":
            conn.execute(
                "UPDATE strategies SET owner = 'brain' WHERE owner = ?",
                (normalized,),
            )
        _expire_task_approvals(conn, normalized, datetime.now(timezone.utc).isoformat())
        conn.execute("DELETE FROM agent_tasks WHERE agent_id = ?", (normalized,))
        conn.execute("DELETE FROM agents WHERE id = ?", (normalized,))
    log.info("Deleted agent: %s", agent_id)


def inspect_agent(agent_id: str) -> dict:
    """Get full agent details including recent tasks and memory."""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if not row:
            return {"error": f"Agent not found: {agent_id}"}
        agent = agent_without_token(dict(row))

        # Recent tasks
        tasks = conn.execute(
            "SELECT id, type, title, status, created_at, completed_at FROM agent_tasks WHERE agent_id = ? ORDER BY created_at DESC LIMIT 10",
            (agent_id,),
        ).fetchall()
        agent["recent_tasks"] = [dict(t) for t in tasks]

        # Pending task count
        pending = conn.execute(
            "SELECT COUNT(*) as c FROM agent_tasks WHERE agent_id = ? AND status = 'pending'",
            (agent_id,),
        ).fetchone()
        agent["pending_tasks"] = pending["c"]

    # Check for ROLE.md
    agent["has_role_md"] = _has_role_md(agent_id)

    return agent


def list_agents_with_stats() -> list[dict]:
    """List all agents with task stats."""
    agents = get_agents()
    for agent in agents:
        with get_db() as conn:
            stats = conn.execute(
                """SELECT
                    COUNT(*) FILTER (WHERE status='pending') as pending,
                    COUNT(*) FILTER (WHERE status='done') as completed,
                    COUNT(*) FILTER (WHERE status='failed') as failed,
                    MAX(completed_at) as last_completed
                FROM agent_tasks WHERE agent_id = ?""",
                (agent["id"],),
            ).fetchone()
            if stats:
                agent["pending_tasks"] = stats["pending"]
                agent["completed_tasks"] = stats["completed"]
                agent["failed_tasks"] = stats["failed"]
                agent["last_completed"] = stats["last_completed"]
    return agents
