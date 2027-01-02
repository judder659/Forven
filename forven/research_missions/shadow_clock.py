"""Explicit, separately invoked shadow checks. Never start the application or its workers."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4

from forven.research_missions import shadow_schema
from forven.work_budget import check_work_budget, work_budget

install_schema = shadow_schema.install_clock

INTERVAL_SECONDS = 300
LEASE_SECONDS = 30


def enabled() -> bool:
    """Check the explicit profile before importing config, which can migrate legacy homes."""
    raw = os.environ.get("FORVEN_HOME")
    if os.environ.get("FORVEN_RESEARCH_SHADOW_CLOCK") != "1" or not raw:
        return False
    try:
        home = Path(raw).expanduser()
        if not home.is_absolute() or any(
            home.resolve() == (Path.home() / name).resolve() for name in (".forven", ".judex", ".juddex")
        ):
            return False
        target = home / "forven.db"
        if target.is_symlink() or not target.is_file():
            return False

        from forven import config, db
        from forven.research_missions import policy

        return (target == db.FORVEN_DB == config.FORVEN_DB and home == config.FORVEN_HOME == db.FORVEN_HOME
                and policy.shadow_enabled())
    except (OSError, ValueError, RuntimeError):
        return False


def _utc(stamp: str) -> datetime:
    value = datetime.fromisoformat(stamp)
    if value.tzinfo is None:
        raise ValueError("Unverifiable clock time.")
    return value.astimezone(timezone.utc)


def _now() -> datetime:
    from forven.research_missions import policy

    return _utc(policy.now())


def _stamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


def _last(conn: sqlite3.Connection) -> tuple[datetime, str] | None:
    row = conn.execute("SELECT started_at, result FROM research_shadow_clock WHERE id=1").fetchone()
    if not row:
        return None
    if row[1] not in ("running", "checked", "failed"):
        raise ValueError("Unverifiable clock result.")
    return _utc(row[0]), row[1]


def status(conn: sqlite3.Connection) -> dict:
    """Report eligibility and the prior attempt, never infer that a runner is alive."""
    info = {"enabled": enabled(), "last_check": None, "last_result": None, "next_check": None}
    try:
        last = _last(conn)
        if last:
            started, result = last
            # A crash never requires a write during inspection or an immediate retry.
            if result == "running" and _now() >= started + timedelta(seconds=LEASE_SECONDS):
                result = "failed"
            info.update(last_check=_stamp(started), last_result=result,
                        next_check=_stamp(started + timedelta(seconds=INTERVAL_SECONDS)))
    except (sqlite3.Error, TypeError, ValueError, OverflowError):
        info.update(enabled=False, last_result="failed")
    return info


def _claim(conn: sqlite3.Connection) -> tuple[str, datetime] | None:
    """The interval starts at the durable claim, even if the process dies immediately."""
    now = _now()
    last = _last(conn)
    if last and now < last[0] + timedelta(seconds=INTERVAL_SECONDS):
        return None
    token = uuid4().hex
    conn.execute("""
        INSERT INTO research_shadow_clock(id,started_at,result,token) VALUES(1,?,'running',?)
        ON CONFLICT(id) DO UPDATE SET started_at=excluded.started_at,result='running',token=excluded.token
    """, (_stamp(now), token))
    return token, now


def claim_current(conn: sqlite3.Connection, token: str) -> bool:
    """Fence each scheduled effect in the same transaction as the write."""
    if not token or not enabled():
        return False
    check_work_budget()
    row = conn.execute("""
        SELECT started_at FROM research_shadow_clock WHERE id=1 AND token=? AND result='running'
    """, (token,)).fetchone()
    if not row:
        return False
    started = _utc(row[0])
    return started <= _now() < started + timedelta(seconds=LEASE_SECONDS)


def tick() -> str:
    """Attempt one slot. A late owner cannot acknowledge its successor's work."""
    if not enabled():
        return "off"

    from forven import db
    from forven.research_missions import coordination

    deadline = time.monotonic() + LEASE_SECONDS
    with db.get_db_immediate(timeout_seconds=0.5) as conn:
        if not enabled():
            return "off"
        claim = _claim(conn)
    if not claim:
        return "waiting"

    token, started = claim
    until = started + timedelta(seconds=LEASE_SECONDS)
    result = "failed"
    try:
        with work_budget(deadline):
            if not enabled():
                return "off"
            if not started <= _now() < until:
                return "failed"
            check_work_budget()
            coordination.scheduled_replay(token)
            check_work_budget()
    except Exception:
        # Do not copy exceptions, credentials or source material to status or console.
        pass
    else:
        result = "checked"

    if not enabled():
        return "off"
    with db.get_db_immediate(timeout_seconds=0.5) as conn:
        if not enabled():
            return "off"
        if time.monotonic() >= deadline or not started <= _now() < until:
            return "failed"
        changed = conn.execute("""
            UPDATE research_shadow_clock SET result=?,token=NULL
            WHERE id=1 AND result='running' AND token=?
        """, (result, token)).rowcount
    return result if changed else "failed"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reconcile the isolated paper shadow queue every five minutes.")
    parser.add_argument("--once", action="store_true", help="Check one due batch and exit.")
    once = parser.parse_args(argv).once
    try:
        while True:
            try:
                result = tick()
            except Exception:
                result = "failed"
            if result == "off":
                print("Shadow clock disabled. Check the separate profile and rehearsal opt-ins.", file=sys.stderr)
                return 2
            if result == "failed":
                print("Shadow check failed. Check the rehearsal profile and its storage.", file=sys.stderr)
            if once:
                if result != "failed":
                    print("Shadow queue checked." if result == "checked" else "Next shadow check is not due.")
                return int(result == "failed")
            # Never catch up missed slots or spin on lock failures.
            time.sleep(INTERVAL_SECONDS)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
