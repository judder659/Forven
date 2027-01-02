"""Child process for run_paper_pilot. Never import Forven until inside the isolated copy."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import TextIO

ROOT = Path(__file__).resolve().parents[1]
_NETWORK_ATTEMPTS: list[str] = []


def require(condition: object, reason: str) -> None:
    if not condition:
        raise RuntimeError(reason)


def _offline(event: str, args: tuple) -> None:
    # urllib3 probes IPv6 at import. Report unavailable without binding a socket.
    if event == "socket.bind" and args[1] == ("::1", 0):
        raise OSError("IPv6 unavailable in paper replay")
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.sendmsg", "socket.bind"}:
        _NETWORK_ATTEMPTS.append(event)
        raise RuntimeError("Network operation denied in paper replay")


class Tape:
    """Keep future synthetic closes outside the profile until their actual UTC close."""

    def __init__(self, conn: sqlite3.Connection, midnight: datetime) -> None:
        from tests.mission_paper_helpers import seed_book

        self.rows: dict[str, deque] = {}
        self.start = (midnight - timedelta(days=21)).timestamp()
        self.counts = {"trades": 0, "scanner_signal_results": 0}
        tables = ("strategies", "strategy_events", *self.counts)
        with closing(sqlite3.connect(":memory:")) as source:
            for table in tables:
                source.execute(conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0])
            seed_book(source, (midnight + timedelta(days=14)).isoformat(), windows=5)
            for table in tables:
                if table in self.counts:
                    stamp = "closed_at" if table == "trades" else "ts"
                    self.rows[table] = deque(source.execute(f"SELECT {stamp},* FROM {table} ORDER BY {stamp},id"))
                else:
                    for row in source.execute(f"SELECT * FROM {table}"):
                        conn.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in row)})", row)

    def release(self, conn: sqlite3.Connection, now: datetime) -> None:
        for table, rows in self.rows.items():
            while rows and datetime.fromisoformat(rows[0][0]) <= now:
                _, *row = rows.popleft()
                conn.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in row)})", row)
                self.counts[table] += 1


def _account(conn: sqlite3.Connection, tape: Tape) -> dict:
    from forven.research_holdout import HOLDOUT_RESULT_TYPE

    counts = {name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] for name in (
        "research_decisions", "research_grant_usage", "research_missions", "agent_tasks", "agent_model_calls",
        "research_reservations", "research_planning_calls", "gauntlet_workflows", "idea_submissions", *tape.counts,
    )}
    require(all(counts[table] == expected for table, expected in tape.counts.items()), "Replay evidence drift")
    require(all(counts[t] == 2 for t in ("research_decisions", "research_grant_usage", "research_missions")),
            "Unexpected research admission")
    require(counts["agent_tasks"] == counts["agent_model_calls"] == counts["research_reservations"] == 1,
            "Unexpected worker effect")
    require(not any(counts[t] for t in ("research_planning_calls", "gauntlet_workflows", "idea_submissions")),
            "Unpermitted work")
    require(conn.execute("SELECT COUNT(*) FROM strategies WHERE stage='paper' AND status='paper'").fetchone()[0] == 3
            and conn.execute("SELECT COUNT(*) FROM strategies").fetchone()[0] == 3, "Unexpected strategy state")
    require(not conn.execute("SELECT 1 FROM backtest_results WHERE result_type=?", (HOLDOUT_RESULT_TYPE,)).fetchone(),
            "Protected usage changed")
    charge = conn.execute("SELECT state,route,settled_tokens,settled_microusd FROM research_reservations").fetchone()
    require(tuple(charge) == ("settled", "local_fixture", 16, 0), "Unreconciled receipt")
    active = conn.execute("SELECT COUNT(*) FROM research_grant_usage WHERE released_at IS NULL").fetchone()[0]
    require(conn.execute("SELECT COUNT(*) FROM research_worker_assignments WHERE ended_at IS NULL").fetchone()[0]
            == active, "Unexpected worker occupancy")
    return {"calls": counts["agent_model_calls"], "debits": counts["research_grant_usage"], "tokens": charge[2],
            "microusd": charge[3], "active": active, "ticks": counts["scanner_signal_results"], "trades": counts["trades"]}


def _restore(conn: sqlite3.Connection, tape: Tape) -> None:
    with closing(sqlite3.connect(":memory:")) as restored:
        conn.backup(restored)
        require(restored.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "Restore integrity")
        require(_account(restored, tape) == _account(conn, tape), "Restore counters")
        for name in ("research_grant_usage", "research_decisions", "research_decision_events",
                     "research_reservations", "agent_model_calls"):
            sql = f"SELECT * FROM {name} ORDER BY rowid"
            require(list(restored.execute(sql)) == list(map(tuple, conn.execute(sql))), "Restore changed receipts")


async def _pulse() -> None:
    from forven import runtime_worker as pool, scheduler

    require(not scheduler.get_enabled_jobs(), "Unexpected scheduled job in offline exercise")
    await scheduler.tick()
    require(await pool.process_brain_tasks_once(limit=1) == 0, "Unexpected Brain job")


async def exercise(run_id: str, revision: str, mode: str, sink: TextIO) -> None:
    import psutil
    from fastapi import Request, Response

    from forven import config, db, runtime_stack, runtime_worker as pool, system_pause
    from forven.research_missions import research_pilot as pilot, research_policy as grants, research_runner as runner
    from forven.routers.research_missions import research_overview

    def now() -> datetime:
        return datetime.now(timezone.utc)

    def authorize(version: int, scope: str) -> None:
        pilot.change(grants.Change(expected_version=version, mode="autonomous", grant={
            "scopes": [scope], "max_experiments": 1, "concurrency": 1,
            "expires_at": (now() + timedelta(days=10)).isoformat(),
            "daily_tokens": 16, "weekly_tokens": 16,
        }))

    require(db.FORVEN_DB == ROOT.parent / "profile" / "forven.db", "Unexpected database")
    db.init_db()
    require(pool.acquire_runtime_worker_lock(), "Runtime ownership unavailable")
    owner = pool.runtime_lock_guard(config.FORVEN_HOME)
    try:
        runtime_stack.configure_scheduler()
        require(pilot.status()["effective_mode"] == "directed", "Unexpected starting policy")
        with db.get_db_immediate() as conn:
            conn.execute("UPDATE scheduler_jobs SET enabled=0")
            for agent in ("simulation-agent", "quant-researcher"):
                conn.execute("INSERT INTO agents(id,name,role,enabled) VALUES (?,?,?,1)", (agent, agent, agent))
        system_pause.set_system_mode("auto")
        authorize(0, "synthetic")
        await _pulse()
        require(runner.runtime_tick(owner) == "completed", "First admission failed")
        require(await pool.process_agent_tasks_once(concurrency=1) == 1, "Missing comparison")
        await asyncio.gather(*pool._active_agent_tasks)
        authorize(1, "paper_gap")
        with db.get_db_immediate() as conn:
            tape = Tape(conn, now().replace(hour=0, minute=0, second=0, microsecond=0))
        proc = psutil.Process()
        seq, restored_day = 0, None
        began = time.monotonic()
        while True:
            # Keep the release, coordinator receipt and forward cutoff on the
            # same UTC date when a sample falls just before midnight.
            stamp = now()
            midnight = stamp.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            until_midnight = (midnight - stamp).total_seconds()
            if until_midnight <= 2:
                await asyncio.sleep(until_midnight)
            with db.get_db_immediate() as conn:
                released = now()
                tape.release(conn, released)
            await _pulse()
            result = runner.runtime_tick(owner)
            require(result in ("completed", "waiting") and owner(), "Missed coordinator tick")
            require(await pool.process_agent_tasks_once(concurrency=1) == 0, "Duplicate comparison")
            start_read = time.monotonic()
            overview = research_overview(Request({"type": "http", "query_string": b""}), Response())
            latency = time.monotonic() - start_read
            require(overview["policy"]["effective_mode"] == "autonomous", "Grant unavailable")
            rows = {item["scope"]: item for item in overview["items"]}
            require(set(rows) == {"synthetic", "paper_gap"}, "Missing decision")
            first, paper = rows["synthetic"], rows["paper_gap"]
            require(first["state"] == "completed" and first["outcome"] == "contradicted" and not first["receipt_hold"],
                    "Expected a verified negative comparison")
            complete = paper["state"] == "completed"
            require(paper["state"] in ("dispatched", "completed"), "Unexpected paper state")
            if complete:
                require(paper["outcome"] == "persisted" and len(paper["alternatives"]["options"]) == 3,
                        "Expected a persistent overlap and three alternatives")
            finished = (seq >= 1 if mode == "smoke" else complete)
            if finished:
                stopped = pilot.change(grants.Change(expected_version=2, mode="stopped"))
                require(stopped["effective_mode"] == "stopped" and runner.runtime_tick(owner) == "inactive", "Stop failed")
                handback = pilot.change(grants.Change(expected_version=3, mode="directed"))
                require(handback["effective_mode"] == "directed" and handback["legacy"]["owner"] == "legacy",
                        "Handback failed")
            day = released.date()
            restored = day != restored_day or finished
            with db.get_db() as conn:
                slot = conn.execute(
                    "SELECT checked_at FROM research_runner_slots WHERE singleton=1 AND version=2 AND result='completed'"
                ).fetchone()
                require(slot is not None, "Missing completed paper coordinator tick")
                checked = datetime.fromisoformat(slot[0]).timestamp()
                values = _account(conn, tape)
                if restored:
                    _restore(conn, tape)
                    restored_day = day
            require(not _NETWORK_ATTEMPTS, "Unexpected network activity")
            require(values["active"] == int(not finished), "Unexpected assignment occupancy")
            wal = db.FORVEN_DB.with_name("forven.db-wal")
            sample = {
                "run_id": run_id, "revision": revision, "mode": mode, "seq": seq, "at": time.time(),
                "elapsed_s": time.monotonic() - began, "event": "handback" if finished else "sample",
                "runner": result, "restored": restored, "outcome": "persisted" if complete else "pending",
                "tape_start": tape.start, "released_at": released.timestamp(), "checked_at": checked,
                "paper_id": paper["id"], "comparison_id": first["id"], "created_at": paper["created_at"],
                "rss": proc.memory_info().rss, "cpu_s": sum(proc.cpu_times()[:2]), "read_ms": latency * 1000,
                "db_bytes": db.FORVEN_DB.stat().st_size, "wal_bytes": wal.stat().st_size if wal.is_file() else 0,
                **values,
            }
            print(json.dumps(sample, allow_nan=False), file=sink, flush=True)
            os.fsync(sink.fileno())
            if finished:
                break
            seq += 1
            await asyncio.sleep(0.1 if mode == "smoke" else 30)
    finally:
        pool.release_runtime_worker_lock()
    require(not owner() and not _NETWORK_ATTEMPTS, "Unexpected network activity or unresolved ownership")


def main() -> None:
    run_id, revision, mode = sys.argv[1:]
    home = ROOT.parent
    require(sys.flags.isolated and ROOT == Path.cwd() and ROOT.name == "source"
            and home.name == f"work-{run_id}" and mode in {"smoke", "sustained"}
            and Path.home() == home / "home" and os.getenv("FORVEN_HOME") == str(home / "profile")
            and not any((home / "profile").iterdir()), "Use the isolated pilot launcher")
    sys.addaudithook(_offline)
    sys.path.insert(0, str(ROOT))
    with (home.parent / "pilot.jsonl").open("x", encoding="utf-8") as sink:
        asyncio.run(exercise(run_id, revision, mode, sink))


if __name__ == "__main__":
    main()
