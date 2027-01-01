"""Isolated paper coordinator. Foreground and supervised runtime ownership are exclusive."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime, timedelta
import os
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4

INTERVAL = 300
_OWNER: ContextVar[Callable[[], bool] | None] = ContextVar("research_runtime_owner", default=None)


def _requested() -> bool:
    owner = _OWNER.get()
    if owner is not None:
        from forven.research_missions import policy

        return owner() and policy.runtime_requested() and policy.shadow_enabled()
    if (os.getenv("FORVEN_RESEARCH_RUNNER") != "1" or os.getenv("FORVEN_RESEARCH_PHASE4") != "1"
            or os.getenv("FORVEN_RESEARCH_RUNTIME") == "1" or os.getenv("FORVEN_API_CONTROL_PLANE_ONLY") != "1"):
        return False
    path = Path(os.environ.get("FORVEN_HOME", ""))
    target = path / "forven.db"
    return (path.is_absolute() and target.is_file() and not target.is_symlink() and
            all(path.resolve() != (Path.home() / p).resolve() for p in (".forven", ".judex", ".juddex")))


class Superseded(Exception):
    """The scheduler slot has moved on. Manual checks have no runner token."""


def require_current(conn: sqlite3.Connection, token: str | None) -> None:
    if token is not None and (not _requested() or not conn.execute(
        "SELECT 1 FROM research_runner_slots WHERE singleton=1 AND token=? AND result='running'", (token,),
    ).fetchone()):
        raise Superseded


def runtime_tick(owner: Callable[[], bool]) -> str:
    """Carry the runtime lock and shutdown guard into each scheduled writer."""
    context = _OWNER.set(owner)
    try:
        return tick()
    finally:
        _OWNER.reset(context)


def tick() -> str:
    """Single scheduled batch. The durable grant, decision and lease own all actual effects."""
    if not _requested():
        return "off"
    from forven import db
    from forven.research_missions import mandates, policy, research_pilot, research_policy, worker

    if not research_policy.enabled():
        return "off"
    token = uuid4().hex
    with db.get_db_immediate(timeout_seconds=1) as conn:
        if not _requested():
            return "off"
        current = research_policy.status(conn)
        version = current["version"]
        # A stale foreground process must not cancel the new owner's
        # assignments in its inactive cleanup path, or vice versa.
        if not current["coordinator_matches"]:
            return "inactive"
        if current["effective_mode"] not in ("assisted", "autonomous"):
            research_pilot._expire(conn, current)
            mandates.settle(conn)
            return "inactive"
        stamp = policy.now()
        last = conn.execute("SELECT version,checked_at FROM research_runner_slots WHERE singleton=1").fetchone()
        if last and last["version"] == version and (
                datetime.fromisoformat(stamp) < datetime.fromisoformat(last["checked_at"]) + timedelta(seconds=INTERVAL)):
            return "waiting"
        conn.execute("""INSERT INTO research_runner_slots(singleton,version,checked_at,token,result) VALUES(1,?,?,?,'running')
            ON CONFLICT(singleton) DO UPDATE SET version=excluded.version,checked_at=excluded.checked_at,
                token=excluded.token,result='running',reason=NULL""", (version, stamp, token))
    outcome, reason = "failed", "The last check was interrupted. Inspect the saved receipts."
    try:
        result = research_pilot.cycle(research_pilot.Cycle(expected_version=version), runner_token=token)
        # These are fixed coordinator messages. Do not copy exception text,
        # model replies or source records into a runner diagnostic.
        if result["id"]:
            reason = "A research decision was recorded. Inspect its current status."
        elif result["reason"] in (
            "No new evidence warrants another comparison.",
            "General research alone has no runnable study. Select a specific comparison or paper follow-up.",
            "The grant has no experiments remaining.",
            "Waiting for already funded research to finish.",
            "No eligible worker or shared slot. Check the assignment requirements.",
            "The grant ends before a complete forward week can be observed.",
            "The daily research allowance cannot cover this comparison.",
            "The weekly research allowance cannot cover this comparison.",
        ):
            reason = result["reason"]
        else:
            reason = "The current evidence or scope could not support new work."
        # Only the explicitly isolated foreground pilot needs a worker here.
        # Integrated work competes for its usual slot in the shared agent pool.
        if _OWNER.get() is None:
            worker.process_one(delegated_only=True, policy_version=version, runner_token=token)
        with db.get_db_immediate(timeout_seconds=1) as conn:
            require_current(conn, token)
            mandates.settle(conn)
        outcome = "completed"
    except Superseded:
        return "failed"
    finally:
        with db.get_db_immediate(timeout_seconds=1) as conn:
            if outcome == "failed":
                reason = "The last check was interrupted. Inspect the saved receipts."
            conn.execute("UPDATE research_runner_slots SET result=?,reason=? WHERE token=?", (outcome, reason, token))
    return outcome


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the separately authorized, offline coordination exercise.")
    parser.add_argument("--once", action="store_true")
    once = parser.parse_args(argv).once
    try:
        while True:
            try:
                result = tick()
            except Exception:
                result = "failed"
            if result == "off":
                print("Research runner is off. Check the disposable profile and opt-ins.", file=sys.stderr)
                return 2
            if result == "failed":
                print("The research check could not finish. Inspect the saved decisions.", file=sys.stderr)
            if once:
                print(result)
                return int(result == "failed")
            time.sleep(INTERVAL)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
