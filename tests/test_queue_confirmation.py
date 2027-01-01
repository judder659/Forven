"""Compare the frozen timing reference with real admissions and headless worker claims."""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest

from forven import db, runtime_worker, scheduler, strategy_creation as creation, system_pause
from forven.agent_claims import start_claim
from forven.api_core import put_settings_section
from scripts import queue_confirmation as study

FROZEN = "b0f8c3235cf5088599f26dc41b00e2cb66c7eb687e05f06ac16fae76da9fe6f8"


def _apply(limit: int) -> dict:
    put_settings_section("research", {"research_settings": {
        "strategy_creation_max_in_flight": limit, "strategy_creation_daily_budget": study.DAILY,
        "outside_idea_share_pct": 0,
    }})
    assert creation.creation_settings() == {
        "max_in_flight": limit, "daily_budget": study.DAILY, "outside_idea_share_pct": 0,
    }
    return db.kv_get("forven:settings")["research_settings"]


def setup_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    def offline(*args: object, **kwargs: object) -> None:
        pytest.fail("No external services or protected strategy trials in an offline replay.")

    for name in ("socket.socket.connect", "socket.create_connection", "socket.getaddrinfo",
                 "socket.socket.sendto", "forven.research_holdout.unsealed"):
        monkeypatch.setattr(name, offline)
    for key, value in (("_AGENT_TASK_COMPLETION_GRACE_SECONDS", 0), ("_agent_claim_lock", None),
                       ("_agent_claim_cursor", 0), ("_active_agent_tasks", set()), ("_mission_handlers", None)):
        monkeypatch.setattr(runtime_worker, key, value)
    with db.get_db_immediate() as conn:
        conn.execute("INSERT OR IGNORE INTO agents(id,name,role,enabled) VALUES(?,?,?,1)",
                     (creation.CREATION_AGENT_ID, "Developer", creation.CREATION_AGENT_ID))
    system_pause.set_system_mode("auto")
    assert scheduler._load_runtime_scheduler_tuning()["ideation_interval_minutes"] * 60 == study.TICK
    assert scheduler._load_runtime_scheduler_tuning()["scanner_signal_interval_minutes"] == 5


async def observed(
    monkeypatch: pytest.MonkeyPatch, row: dict, limit: int,
) -> tuple[list[int], list[int], int]:
    """Virtual service time, real claims. Skip polling only when no claim is possible."""
    ids: list[int] = []
    admitted: list[int] = []
    claimed: list[int] = []
    finish = asyncio.Event()
    started = asyncio.Event()
    end = None
    now = 0

    async def respond(agent: dict, task: dict) -> dict:
        nonlocal end
        assert end is None and agent["id"] == creation.CREATION_AGENT_ID
        assert task["type"] == creation.CREATION_TASK_TYPE and task["id"] == ids[len(claimed)]
        with db.get_db_immediate() as conn:
            claim = start_claim(conn, agent["id"], task, pending_handoff=False)
        end = now + row["seconds"][len(claimed)]
        claimed.append(now)
        started.set()
        await finish.wait()
        with db.get_db_immediate() as conn:
            updated = conn.execute("""
                UPDATE agent_tasks SET status='done'
                WHERE id=? AND agent_id=? AND status='running' AND started_at=?
            """, (claim.task_id, agent["id"], claim.started_at))
            assert updated.rowcount == 1
        end = None
        return {"ok": True}

    monkeypatch.setattr(runtime_worker, "_run_agent_task", respond)
    for now in range(86400):
        if now == end:
            finish.set()
            await asyncio.wait_for(asyncio.gather(*runtime_worker._active_agent_tasks), timeout=10)
            assert end is None
            finish.clear()
            if len(claimed) == study.DAILY:
                return admitted, claimed, now
        refill = now % study.TICK == 0
        if refill:
            cycle = creation.run_creation_cycle()
            assert cycle["max_in_flight"] == limit
            added = cycle.get("task_ids", [])
            ids.extend(added)
            admitted.extend([now] * len(added))
        if now % study.POLL or (not refill and (end is not None or len(ids) == len(claimed))):
            continue
        started.clear()
        count = await runtime_worker.process_agent_tasks_once(concurrency=study.HOST_SLOTS)
        if count:
            assert count == 1
            await asyncio.wait_for(started.wait(), timeout=10)
            assert len(runtime_worker._active_agent_tasks) == 1
            if now == 0:
                assert await runtime_worker.process_agent_tasks_once(concurrency=study.HOST_SLOTS) == 0
    pytest.fail("The frozen daily queue did not drain.")


@pytest.mark.parametrize("index", range(6))
def test_balanced_admissions_and_claims(forven_db: Path, monkeypatch: pytest.MonkeyPatch, index: int) -> None:
    plan = study.read_plan(study.ROOT / "plan.json", FROZEN)
    row = plan["queues"][index]
    setup_worker(monkeypatch)
    original = _apply(2)
    image = forven_db.with_name("before-claims.db")
    with closing(sqlite3.connect(forven_db)) as source, closing(sqlite3.connect(image)) as baseline:
        source.backup(baseline)
    for limit in (row["first"], 6 - row["first"]):
        assert _apply(limit) == {**original, "strategy_creation_max_in_flight": limit}
        admitted, claimed, elapsed = asyncio.run(observed(monkeypatch, row, limit))
        reference = study.reference(row, limit)
        assert admitted == reference["admitted_s"]
        assert claimed == reference["claimed_s"]
        assert elapsed == reference["elapsed_s"]
        assert creation.creation_task_counts() == {"created_today": study.DAILY, "in_flight": 0}
        assert _apply(2) == original
        with closing(sqlite3.connect(forven_db)) as conn:
            settings = conn.execute("SELECT value FROM kv WHERE key='forven:settings'").fetchone()[0]
            assert json.loads(settings)["research_settings"] == original
            assert conn.execute("SELECT count(*) FROM agent_model_calls").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM strategies").fetchone()[0] == 0
            # Both sides must see exactly the same queue, roster and budgets.
            with closing(sqlite3.connect(image)) as clean:
                clean.backup(conn)


@pytest.mark.parametrize("fault", ["missing", "failure", "duplicate", "scan"])
def test_challenge_costs_and_negative_results(fault: str) -> None:
    row = study.generate("01" * 32)["queues"][0]
    pair = {"two": study.reference(row, 2, fault=fault), "four": study.reference(row, 4, fault=fault)}
    assert study.classify([pair]) == ("insufficient_evidence" if fault == "missing" else "workload_limit")
    for side in pair.values():
        assert side["cost_microusd"] == 24000
        assert side["valid"] + side["failed"] + side["duplicates"] + side["missing"] == study.DAILY
        assert side["valid_rejections"] == 3
        if fault in ("failure", "duplicate"):
            assert side["valid"] == 10 and side["cost_per_valid_microusd"] == 2400


def test_reference_is_separate_and_rejects_changes(tmp_path: Path) -> None:
    plan = study.generate("02" * 32)
    original = study.digest(plan)
    report = study.report(plan)
    assert report["plan_sha256"] == original
    assert len(report["omit_one_queue_gain_pct"]) == len(plan["queues"])
    path = tmp_path / "settings.json"
    plan["queues"][0]["seconds"][0] += 1
    path.write_text(json.dumps(plan))
    for digest in (original, study.digest(plan)):
        with pytest.raises(ValueError):
            study.read_plan(path, digest)
    with pytest.raises(ValueError):
        study.report(plan)


def test_archived_reference_reproduces() -> None:
    plan = study.read_plan(study.ROOT / "plan.json", FROZEN)
    assert study.digest(study.report(plan)) == study.digest(json.loads((study.ROOT / "reference.json").read_bytes()))
    for seed in ("00", "01", "02", "03"):
        prior = {tuple(row["seconds"]) for row in study.generate(seed * 32)["queues"]}
        assert not prior.intersection(tuple(row["seconds"]) for row in plan["queues"])
