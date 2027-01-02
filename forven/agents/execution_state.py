"""Durable checkpoints and per-response usage for agent task execution."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import importlib
import json
import os
from pathlib import Path
import sqlite3

from forven.agent_claims import current_claim, require_claim
from forven.agent_context import IncompleteTask as IncompleteTask
from forven.agent_billing import Call, reserve_call, settle_response
from forven.agent_spend import task_receipts
from forven.db import agent_checkpoint_key, preserve_legacy_charge


class ToolLimitReached(IncompleteTask):
    """The agent used every tool round without finishing."""


def _effect_key(name: str, arguments: dict) -> str:
    encoded = json.dumps([name, arguments], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _write_path(path: str) -> str:
    # Only the interior of a workspace path can have redundant separators
    # or '.' components. The allow-list checks the literal prefix and suffix.
    # A rejected './notes/file.md' must not suppress a valid 'notes/file.md'.
    parts = path.replace(os.altsep or os.sep, os.sep).split(os.sep)
    if len(parts) < 2 or parts[0] in ("", ".") or parts[-1] in ("", "."):
        return path
    normalized = Path(path)
    if os.path.normcase(parts[0]) != parts[0] or os.path.normcase(normalized.suffix) != normalized.suffix:
        return path
    # Match Path(root) / filename without resolving links or '..'.
    return os.path.normcase(str(normalized))


def _prior_write_paths(messages: list[dict]) -> Iterator[str]:
    """Read path spellings from both supported formats of legacy assistant turns."""
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        blocks = message.get("content")
        if isinstance(blocks, list):
            for block in blocks:
                args = block.get("input") if isinstance(block, dict) else None
                if isinstance(args, dict) and isinstance(args.get("path"), str):
                    yield args["path"]
        for item in message.get("tool_calls") or []:
            fn = item.get("function") if isinstance(item, dict) else None
            if isinstance(fn, dict):
                try:
                    args = json.loads(fn.get("arguments"))
                except (ValueError, TypeError):
                    continue
                if isinstance(args, dict) and isinstance(args.get("path"), str):
                    yield args["path"]


@contextmanager
def task_write(task_id: int) -> Iterator[sqlite3.Connection]:
    """Keep queue mutations and checkpoint writes owned by one execution."""
    with importlib.import_module("forven.db").kv_write_scope() as conn:
        require_claim(conn, task_id)
        yield conn


@dataclass
class ExecutionState:
    task_id: int
    agent_id: str
    checkpoint: dict

    def save(self, **values: object) -> None:
        checkpoint = {**self.checkpoint, **values}
        with task_write(self.task_id):
            importlib.import_module("forven.db").kv_set(agent_checkpoint_key(self.task_id), checkpoint)
        self.checkpoint = checkpoint

    def begin_effect(self, name: str, arguments: dict) -> str | None:
        """Write intent before dispatch. Reuse a confirmed effect only across attempts of this task."""
        claim = current_claim.get()
        if claim is None:
            return None
        if self.checkpoint.get("intent"):
            raise IncompleteTask("Review the interrupted tool before starting another action.")
        effects = self.checkpoint.get("effects", {})
        previous = None
        if name == "write_file":
            # A retried provider may now spell out the original default.
            arguments = {"path": arguments.get("path"), "content": arguments.get("content"),
                         "append": arguments.get("append", True)}
            # Preserve exact receipts from before path normalization.
            previous = effects.get(_effect_key(name, arguments))
            if isinstance(arguments["path"], str):
                arguments["path"] = _write_path(arguments["path"])
        key = _effect_key(name, arguments)
        previous = effects.get(key) or previous
        if not previous and effects and name == "write_file":
            # Older checkpoints used the unnormalized path in their receipt.
            # The prior message supplies only the spelling. Require the hash
            # of the full input, including content and append mode, to match.
            for path in _prior_write_paths(self.checkpoint.get("messages") or []):
                if _write_path(path) == arguments["path"]:
                    previous = effects.get(_effect_key(name, {**arguments, "path": path}))
                    if previous:
                        break
        if previous and previous["claim"] != claim.started_at:
            return previous["result"]
        self.save(inflight=True, intent={"name": name, "key": key, "claim": claim.started_at})
        return None

    def finish_effect(self, result: str) -> None:
        """Keep the round inflight until all results are attached to its assistant turn."""
        intent = self.checkpoint["intent"]
        effects = dict(self.checkpoint.get("effects", {}))
        effects[intent["key"]] = {**intent, "result": result[:5000]}
        self.save(intent=None, effects=effects)

    def defer_unfunded_effect(self, messages: list[dict]) -> None:
        """Close only this claim's proven pre-dispatch refusal, never an older intent."""
        db = importlib.import_module("forven.db")
        claim = current_claim.get()
        intent = self.checkpoint.get("intent")
        key = agent_checkpoint_key(self.task_id)
        with task_write(self.task_id) as conn:
            saved = db.kv_get(key)
            if (
                not claim or not isinstance(intent, dict) or intent.get("claim") != claim.started_at
                or intent.get("name") != "extrapolate_strategy_spec_from_artifact"
                or not isinstance(saved, dict) or saved.get("intent") != intent
                or db.unresolved_agent_call(conn, self.task_id)
            ):
                raise IncompleteTask("Review the outstanding tool or provider request before resuming.")
            checkpoint = {**saved, "messages": messages, "inflight": False, "intent": None, "billing_preflight": True}
            db.kv_set(key, checkpoint)
        self.checkpoint = checkpoint

    def clear(self) -> None:
        # Remove the row: an empty one per finished task was kept forever.
        with task_write(self.task_id):
            importlib.import_module("forven.db").kv_delete(agent_checkpoint_key(self.task_id))
        self.checkpoint = {}


current_execution: ContextVar[ExecutionState | None] = ContextVar("agent_execution", default=None)


def load_execution(task_id: int, agent_id: str) -> ExecutionState:
    checkpoint = importlib.import_module("forven.db").kv_get(agent_checkpoint_key(task_id), {})
    return ExecutionState(task_id, agent_id, checkpoint if isinstance(checkpoint, dict) else {})


def record_response(provider: str, model_id: str, usage: dict, *, call: Call | None = None) -> None:
    """Settle one provider response before tool execution, even on the last attempt."""
    state = current_execution.get()
    if call is None and state is not None:
        # Backwards-compatible entry for callers already holding a response.
        call = reserve_call(provider, model_id, task_id=state.task_id, agent_id=state.agent_id, token="")
    settle_response(call, usage)


def task_usage(task_id: int) -> dict | None:
    """Use per-call usage, including unpriced estimates and unresolved requests."""
    with importlib.import_module("forven.db").get_db() as conn:
        conn.execute("BEGIN")
        return task_receipts(conn, [task_id]).get(task_id)


def block_task(task_id: int, reason: str, partial: str = "") -> dict:
    import json
    output = {"completion_state": "incomplete", "reason": reason, "response": partial}
    with task_write(task_id) as conn:
        row = conn.execute("SELECT output_data FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        try:
            prior = json.loads(row["output_data"] or "{}") if row else {}
        except (TypeError, ValueError):
            prior = {}
        output = {**(prior if isinstance(prior, dict) else {}), **output}
        conn.execute("UPDATE agent_tasks SET status='blocked', error=?, output_data=?, completed_at=? WHERE id=?",
                     (reason, json.dumps(output), datetime.now(timezone.utc).isoformat(), task_id))
    return output


def resume_checkpoint(task_id: int) -> dict:
    """Queue only a verified checkpoint; never erase an uncertain tool boundary."""
    from fastapi import HTTPException

    from forven.research_missions.brain_missions import assignment_hold

    db = importlib.import_module("forven.db")
    with db.get_db() as conn:
        row = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        if row and db.agent_task_is_mission(conn, task_id):
            raise HTTPException(409, "Use Missions to resume a directed comparison.")
    if not row:
        raise HTTPException(404, "Task not found")
    if row["dismissed_at"]:
        raise HTTPException(409, "This task was dismissed; review the retained candidate task instead.")
    saved = load_execution(task_id, row["agent_id"]).checkpoint
    resumable = any(saved.get(key) for key in ("messages", "pending_handoff", "data_preflight", "billing_preflight"))
    if row["status"] != "blocked" or saved.get("inflight") or saved.get("intent") or not resumable:
        raise HTTPException(409, "No safe checkpoint to resume. Inspect the task and reconcile any uncertain tool outcome.")
    if row["type"] in {"generate_strategies", "develop_candidate"}:
        import json
        candidate_readiness = importlib.import_module("forven.strategies.idea_readiness").candidate_readiness

        try:
            payload = json.loads(row["input_data"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        payload = payload if isinstance(payload, dict) else {}
        if payload.get("hypothesis_id"):
            report = candidate_readiness(dict(row), payload)
            if not report["can_generate"]:
                raise HTTPException(409, "Candidate inputs are still blocked: " + " ".join(report["issues"]))
    # Candidate readiness can be expensive. Recheck task identity, approval
    # and the captured checkpoint together after it finishes, before queuing.
    with db.get_db_immediate() as conn, db.kv_read_scope(connection=conn):
        current = conn.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        if db.agent_task_is_mission(conn, task_id):
            raise HTTPException(409, "Use Missions to resume a directed comparison.")
        if current != row or load_execution(task_id, row["agent_id"]).checkpoint != saved:
            raise HTTPException(409, "Task or tool state changed. Refresh and inspect the latest checkpoint.")
        if reason := assignment_hold(conn, current):
            raise HTTPException(409, reason)
        if db.unresolved_agent_call(conn, task_id):
            raise HTTPException(409, "Reconcile the outstanding provider receipt before resuming this task.")
        if db.agent_task_is_retired(conn, row["agent_id"], row["type"]):
            raise HTTPException(409, "This agent task is retired. Check Live Trades for any unresolved orders.")
        if db.task_approval_blocks_resume(conn, task_id, row["display_id"]):
            raise HTTPException(409, "Review this task in Approvals before resuming a checkpoint.")
        preserve_legacy_charge(conn, task_id)
        changed = conn.execute(
            "UPDATE agent_tasks SET status='pending',retry_at=NULL,started_at=NULL,completed_at=NULL,error=NULL "
            "WHERE id=? AND status='blocked'", (task_id,),
        ).rowcount
        if changed == 1:
            db.record_queue_reentry(conn, task_id)
    if changed != 1:
        raise HTTPException(409, "Task state changed; refresh before trying again")
    return {"ok": True, "task_id": task_id, "status": "pending"}
