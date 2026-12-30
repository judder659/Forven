"""Entry point for one offline replay pair or an independent restart readback.

Run only from the private source copy made by settings_study.execute. Importing
this module must never initialize an app, open a profile or change a setting.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

_PROFILE: Path | None = None


def _require_profile() -> None:
    if _PROFILE is None or os.environ.get("FORVEN_HOME") != str(_PROFILE):
        raise RuntimeError("Settings replay requires a verified disposable profile.")


def _offline(event: str, args: tuple) -> None:
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "subprocess.Popen", "os.system"}:
        raise PermissionError("External services are unavailable in a settings replay.")


def _check_profile() -> tuple[int, bool]:
    global _PROFILE
    root = Path(__file__).resolve().parents[2]
    index = int(sys.argv[1])
    restart = sys.argv[2] == "restart"
    work = root / f"pair-{index}"
    home = work / ("restored" if restart else "profile")
    if (__name__ != "__main__" or not sys.flags.isolated or not root.name.startswith("forven-settings-")
            or Path.cwd() != work or Path.home() != work or home.is_symlink()
            or os.environ.get("FORVEN_HOME") != str(home) or home.exists() != restart):
        raise RuntimeError("Expected a disposable settings profile.")
    sys.addaudithook(_offline)
    sys.path.insert(0, str(root))
    from forven import db

    if db.FORVEN_DB != home / "forven.db" or db.FORVEN_DB.is_symlink():
        raise RuntimeError("Settings replay database is outside the disposable profile.")
    _PROFILE = home
    return index, restart


def _effective(limit: int) -> dict:
    _require_profile()
    from forven import db, strategy_creation
    from forven.research_missions.settings_study_replay import DAILY

    saved = db.kv_get("forven:settings")["research_settings"]
    effective = strategy_creation.creation_settings()
    if (saved["strategy_creation_max_in_flight"] != limit
            or effective != {"max_in_flight": limit, "daily_budget": DAILY, "outside_idea_share_pct": 0}):
        raise RuntimeError("The worker did not observe the saved capacity.")
    return saved


def _apply(limit: int) -> dict:
    _require_profile()
    from forven.api_core import put_settings_section
    from forven.research_missions.settings_study_replay import DAILY

    put_settings_section("research", {"research_settings": {
        "strategy_creation_max_in_flight": limit, "strategy_creation_daily_budget": DAILY,
        "outside_idea_share_pct": 0,
    }})
    return _effective(limit)


def _measure(index: int, limit: int) -> dict:
    _require_profile()
    from forven import db, strategy_creation
    from forven.agent_claims import start_claim
    from forven.research_missions.settings_study_replay import TICK_MIN, replay, workload

    agent = strategy_creation.CREATION_AGENT_ID
    admitted: list[int] = []
    claims = []
    running = False

    def dispatch(minute: int, finished: int | None) -> tuple[int, int]:
        nonlocal running
        # Only simulated responses close tasks, and only under their exact claims.
        if finished is not None:
            if not running or finished != len(claims) - 1:
                raise RuntimeError("Unexpected replay completion.")
            with db.get_db_immediate() as conn:
                claim = claims[finished]
                changed = conn.execute(
                    "UPDATE agent_tasks SET status='done' WHERE id=? AND agent_id=? "
                    "AND status='running' AND started_at=?", (claim.task_id, agent, claim.started_at),
                ).rowcount
                if changed != 1:
                    raise RuntimeError("A replay claim was lost.")
            running = False
        _effective(limit)
        added = []
        if minute % TICK_MIN == 0:
            cycle = strategy_creation.run_creation_cycle()
            if cycle.get("max_in_flight") != limit:
                raise RuntimeError("The scheduler did not observe the effective admission limit.")
            added = cycle.get("task_ids", [])
            admitted.extend(added)
        # Match runtime_worker.process_agent_tasks_once for this one identity,
        # without starting a model runner in a settings experiment.
        tasks = [] if running else db.claim_pending_agent_tasks(agent, limit=1)
        if tasks:
            [task] = tasks
            if task["id"] != admitted[len(claims)] or task["type"] != strategy_creation.CREATION_TASK_TYPE:
                raise RuntimeError("The worker did not claim the next admitted idea.")
            with db.get_db_immediate() as conn:
                claims.append(start_claim(conn, agent, task, pending_handoff=False))
            running = True
        with db.get_db() as conn:
            states = conn.execute(
                "SELECT id, status FROM agent_tasks WHERE agent_id=? ORDER BY id", (agent,),
            ).fetchall()
        expected = (["done"] * (len(claims) - int(running)) + ["running"] * int(running)
                    + ["pending"] * (len(admitted) - len(claims)))
        if [tuple(row) for row in states] != list(zip(admitted, expected, strict=True)):
            raise RuntimeError("The recorded queue and execution state disagree.")
        return len(added), len(tasks)

    result = replay(workload(index), limit, dispatch)
    if strategy_creation.creation_task_counts() != {"created_today": len(claims), "in_flight": 0}:
        raise RuntimeError("Replay did not finish cleanly.")
    return result


def _pair(index: int) -> dict:
    _require_profile()
    from forven import db, strategy_creation
    from forven.research_missions.settings_study_replay import ORDER
    from forven.system_pause import set_system_mode

    db.init_db()
    with db.get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO agents(id,name,role,enabled) VALUES(?,?,?,1)",
                     (strategy_creation.CREATION_AGENT_ID, "Strategy Developer", strategy_creation.CREATION_AGENT_ID))
    set_system_mode("auto")
    baseline = _apply(2)
    results = {}
    order = (2, 4) if ORDER[index][1] == "baseline_first" else (4, 2)
    with closing(sqlite3.connect(":memory:")) as snapshot:
        with closing(sqlite3.connect(db.FORVEN_DB)) as source:
            source.backup(snapshot)
        for limit in order:
            # Restore the same clean queue, settings and daily budget on each side.
            with closing(sqlite3.connect(db.FORVEN_DB)) as destination:
                snapshot.backup(destination)
            try:
                if _apply(limit) != {**baseline, "strategy_creation_max_in_flight": limit}:
                    raise RuntimeError("A second research setting changed.")
                results["baseline" if limit == 2 else "variant"] = _measure(index, limit)
            finally:
                if _apply(2) != baseline:
                    raise RuntimeError("The disposable research settings did not roll back.")
            if limit == 4:
                # Preserve the actual rolled-back variant even when it ran first.
                restored = Path.cwd() / "restored" / "forven.db"
                restored.parent.mkdir()
                with closing(sqlite3.connect(db.FORVEN_DB)) as src, closing(sqlite3.connect(restored)) as dst:
                    src.backup(dst)
    return results


if __name__ == "__main__":
    pair_index, readback = _check_profile()
    if readback:
        _effective(2)
        print(json.dumps({"restored_limit": 2}))
    else:
        print(json.dumps(_pair(pair_index)))
