"""Exercise automatic recovery with real claims, isolated data and a simulated AI provider."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from forven import db, runtime_worker as worker
from forven.agents import tools_core
from forven.dataeng import collector, lake
from forven.research_missions import (
    brain_feedback as feedback,
    gap_investigation as planner,
    gap_resolution as gaps,
    mission_evidence,
)
from tests.test_brain_missions import (
    _closed_finding,
    _gap_row as _create_gap,
    _mock_ai_reviewer,
    seeded_env as seeded_env,
)
from tests.test_gap_automatic_recovery import _index
from tests.test_gap_investigation import feed as feed

pytestmark = pytest.mark.usefixtures("seeded_env")


def _gap_row(dataset: str, fields: list[str] | None = None) -> sqlite3.Row:
    gid = _create_gap(dataset, fields)["id"]
    with db.get_db() as conn:
        return conn.execute("SELECT * FROM data_gaps WHERE id=?", (gid,)).fetchone()


def test_parallel_reads_serialize_overlap_and_revalidate_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _gap_row(ref)
        for ref in (
            "series:ohlcv:BTC/USDT@4h",
            "series:oi:BTC/USDT@4h",
            "series:ohlcv:ETH/USDT@4h",
        )
    ]
    barrier = threading.Barrier(2, timeout=5)
    blocked = gaps.key(rows[-1]["id"])
    readers = []
    first_btc = threading.Event()

    def sample(
        conn: sqlite3.Connection, row: sqlite3.Row, source: str, agent: str
    ) -> dict:
        conn.execute("SELECT 1")
        readers.append(conn)
        if "ETH" in source:
            barrier.wait()
            db.kv_set(blocked, {"status": "operator", "reason": "Edited while reading"})
        elif not first_btc.is_set():
            first_btc.set()
            barrier.wait()
        else:
            assert not barrier.n_waiting and len(readers) == 3
        return mission_evidence.gap_proof(source, {"bars": 6})

    monkeypatch.setattr(tools_core, "gap_sample", sample)
    worker._process_data_gaps()
    assert len(set(readers)) == 3
    assert db.kv_get(blocked)["reason"] == "Edited while reading"
    assert sorted(db.kv_get(gaps.key(row["id"]))["status"] for row in rows[:2]) == [
        "reviewing",
        "waiting",
    ]
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 1


@pytest.mark.parametrize("damage", [
    {"plan_remaining": ["workspace:initial.md", None]},
    {"plan": {"sources": [42]}},
    {"plan_index": 2},
    {"plan_index": -1},
    {"plan": None},
    {"override": ["workspace:initial.md"]},
])
def test_malformed_saved_plan_does_not_block_an_unrelated_read(damage: dict) -> None:
    bad = _gap_row("workspace:initial.md")
    good = _gap_row("workspace:matched-sample.md")
    source = "workspace:initial.md"
    state = {
        "status": "pending",
        "next": 0,
        "version": bad["updated_at"],
        "plan_version": bad["updated_at"],
        "plan": {"sources": [source]},
        "source": source,
        **damage,
    }
    db.kv_set(gaps.key(bad["id"]), state)
    with db.get_db() as conn:
        hold, proof, job, _ = worker._probe_gap(conn, bad, state)
        assert hold["stopped"] and not proof and not job

    worker._process_data_gaps()
    saved = db.kv_get(gaps.key(bad["id"]))
    assert saved["status"] == "operator" and saved["stopped"]
    assert saved["reason"] == hold["reason"]
    assert db.kv_get(gaps.key(good["id"]))["status"] == "reviewing"
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 1


def test_selection_reserves_an_aged_read_and_a_turn_for_each_role() -> None:
    rows = [_gap_row(f"series:oi:X{i}/USDT@4h") for i in range(11)]
    ready = _gap_row("DOT/USDT 4h 2025-01-01 through 2025-01-01", ["open_interest"])
    risk = _gap_row("trades:open")
    batch = worker._gap_batch(
        [(r, {}, {"source": gaps.source_for(r, {})}) for r in [*rows, ready, risk]], 9
    )
    assert [r["id"] for r, _, _ in batch[:3]] == [
        ready["id"],
        risk["id"],
        rows[0]["id"],
    ]
    assert len(batch) == 9


def test_slow_brain_turn_refills_and_stops_with_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = gaps.key(_gap_row("workspace:initial.md")["id"])
    monkeypatch.setattr(worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(worker, "_GAP_REFILL_SECONDS", 0.01)

    finished = threading.Event()
    scan = worker._scan_data_gaps

    def refill(stopping: Callable[[], bool] | None = None) -> None:
        scan(stopping)
        finished.set()

    monkeypatch.setattr(worker, "_scan_data_gaps", refill)

    async def busy(limit: int, gateway: object) -> int:
        assert await asyncio.to_thread(finished.wait, 5)
        return 1

    async def run() -> None:
        monkeypatch.setattr(worker, "_process_brain_queue", busy)
        assert await worker.process_brain_tasks_once(limit=1) == 1
        assert db.kv_get(key)["status"] == "reviewing"
        assert not any(
            t.get_coro().__name__ == "_refill_gap_slots" for t in asyncio.all_tasks()
        )

    asyncio.run(run())


@pytest.mark.parametrize("stop", ["cancel", "handoff", "drain"])
def test_refill_checks_ownership_after_read(
    monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    key = gaps.key(_gap_row("workspace:initial.md")["id"])
    reading, release, handoff = threading.Event(), threading.Event(), threading.Event()
    sample = tools_core.gap_sample

    def delayed(conn: sqlite3.Connection, row: sqlite3.Row, source: str, agent: str) -> dict:
        reading.set()
        assert release.wait(5)
        return sample(conn, row, source, agent)

    async def busy(limit: int, gateway: object) -> int:
        assert await asyncio.to_thread(reading.wait, 5)
        if stop == "drain":
            draining.set()
            return 1
        await finish.wait()
        return 1

    async def run() -> None:
        poll = asyncio.create_task(worker.process_brain_tasks_once(limit=1))
        try:
            assert await asyncio.to_thread(reading.wait, 5)
            if stop == "handoff":
                handoff.set()
                finish.set()
            else:
                if stop == "drain":
                    await asyncio.wait_for(draining.wait(), timeout=5)
                poll.cancel()
                await asyncio.sleep(0)
        finally:
            release.set()
        if stop == "handoff":
            assert await poll == 1
        else:
            with pytest.raises(asyncio.CancelledError):
                await poll
        assert not worker._gap_scan_lock.locked()
        assert not db.kv_get(key)
        with db.get_db() as conn:
            assert conn.execute("SELECT count(*) FROM agent_tasks").fetchone()[0] == 0

    finish, draining = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(worker, "_bot_runtime_active", handoff.is_set)
    monkeypatch.setattr(worker, "_GAP_REFILL_SECONDS", 0.01)
    monkeypatch.setattr(worker, "_process_brain_queue", busy)
    monkeypatch.setattr(tools_core, "gap_sample", delayed)
    asyncio.run(run())


def test_headless_worker_finishes_its_review_and_yields_the_next_to_the_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packets = _mock_ai_reviewer(monkeypatch)
    monkeypatch.setattr(worker, "_bot_runtime_active", lambda: bool(packets))
    monkeypatch.setattr(worker, "ensure_brain_keepalive", lambda: False)
    for index in range(2):
        _closed_finding(title=f"Independent study number {index}", target_symbol=f"X{index}/USDT")
    assert asyncio.run(worker.process_brain_tasks_once()) == 0
    assert len(packets) == 1
    with db.get_db() as conn:
        statuses = conn.execute("SELECT skeptic_status FROM brain_mission_memory ORDER BY 1").fetchall()
        assert [row[0] for row in statuses] == ["pending", "reviewed"]


def test_skeptic_and_brain_drain_bounded_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packets = _mock_ai_reviewer(monkeypatch)
    monkeypatch.setattr(worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(worker, "ensure_brain_keepalive", lambda: False)
    mids = [
        _closed_finding(
            title=f"Independent study number {i}", target_symbol=f"X{i}/USDT"
        )
        for i in range(4)
    ]
    assert asyncio.run(worker.process_brain_tasks_once()) == 0
    assert len(packets) == 3
    worker._enqueue_skeptic_feedback()
    worker._enqueue_skeptic_feedback()
    tasks = [(db.kv_get(feedback.key(mid)) or {}).get("task_id") for mid in mids]
    assert len(set(tasks) - {None}) == 3 and tasks.count(None) == 1
    with db.get_db() as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM tasks WHERE type='brain_invoke'"
            ).fetchone()[0]
            == 3
        )


@pytest.mark.parametrize("joint", [True, False])
def test_dvol_uses_requested_currency_and_closed_buckets(
    feed: Path, monkeypatch: pytest.MonkeyPatch, joint: bool
) -> None:
    files = [*lake.enumerate_series(), _index(feed, "BTC", 45), _index(feed, "ETH", 64)]
    files[1].source = "binanceusdm"
    monkeypatch.setattr(lake, "enumerate_series", lambda **kw: files)
    fields = ["iv_btc", "iv_eth"] + (["funding_rate"] if joint else [])
    row = _gap_row("DOT/USDT 4h 2025-01-01 through 2025-01-01", fields)
    worker._process_data_gaps()
    state = db.kv_get(gaps.key(row["id"]))
    assert state["status"] == "reviewing", state
    proof = db.kv_get(feedback.gap_receipt_key(state["child_id"]))
    value = proof["evidence"]
    if joint:
        value = next(
            c["evidence"]
            for c in value["components"]
            if c["source"].startswith("aligned:iv:")
        )
    btc, eth = value["markets"]
    assert btc["source"] == "binanceusdm" and btc["catalog_venue"] == "deribit:index"
    assert "differs" in btc["identity_limit"]
    assert btc["index_currency"] == "BTC" and btc["last"] == {"iv_btc": 45}
    assert eth["index_currency"] == "ETH" and eth["last"] == {"iv_eth": 64}
    assert all(
        m["pair"] == "DOT/USDT"
        and m["availability_delay_seconds"] == 3600
        and m["matched_bars"] == 6
        and not m["future_observations"]
        for m in (btc, eth)
    )
    with db.get_db() as conn:
        assert (
            tools_core.gap_sample(conn, row, state["source"], "quant-researcher")
            == proof
        )


def test_iv_recovery_uses_only_eligible_index_and_replans_old_holds_once(
    feed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = _gap_row("DOT/USDT 4h 2025-01-01 through 2025-01-01", ["iv_eth"])
    key = gaps.key(row["id"])
    prior = gaps.changed(
        {
            "version": row["updated_at"],
            "plan_version": row["updated_at"],
            "plan_revision": 2,
            "plan": {"sources": []},
        },
        "operator",
        "No supported field.",
    )
    db.kv_set(key, prior)
    with db.get_db() as conn:
        (item,) = planner.select_batch(conn)
        assert (
            planner.packet(conn, item, prior, set(), None)["options"][0]["source"]
            == "aligned:iv:DOT/USDT@4h"
        )
    for change in (
        {"plan_revision": 3},
        {"stopped": True},
        {"decision_id": 23},
        {"override": "workspace:initial.md"},
    ):
        db.kv_set(key, {**prior, **change})
        with db.get_db() as conn:
            assert not planner.select_batch(conn)
    monkeypatch.setattr(collector, "collector_settings", lambda: {"enabled": True})
    monkeypatch.setattr(collector, "get_snapshot", lambda: None)
    candidates = [
        SimpleNamespace(
            row=SimpleNamespace(
                stream="iv",
                symbol=ccy,
                venue=venue,
                timeframe="1h",
                frozen=frozen,
                delisted=False,
                id=str(i),
            )
        )
        for i, (ccy, venue, frozen) in enumerate(
            [
                ("BTC", "deribit:index", False),
                ("ETH", "canonical", False),
                ("ETH", "deribit:index", True),
                ("ETH", "deribit:index", False),
            ]
        )
    ]
    monkeypatch.setattr(collector, "build_queue", lambda _: candidates)
    with db.get_db() as conn:
        _, proof, job, _ = worker._probe_gap(
            conn, row, {"source": "aligned:iv:DOT/USDT@4h"}
        )
        assert not proof and job == "3"


def test_large_waiting_queue_leaves_room_for_new_and_dated_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gaps, "BATCH", 20)
    new = _gap_row("workspace:initial.md")
    old = [_gap_row(f"workspace:record{i}.md") for i in range(24)]
    ready = _gap_row("DOT/USDT 4h 2025-01-01 through 2025-01-01", ["open_interest"])
    with db.get_db_immediate() as conn:
        for item in [*old, ready]:
            gaps.save(
                conn,
                item["id"],
                {
                    "version": item["updated_at"],
                    "status": "waiting",
                    "source": gaps.source_for(item, {}),
                    "next": 1 if item == ready else 0,
                },
            )
        ids = [row["id"] for row in gaps.due(conn, {})]
        assert len(ids) == 20 and len(set(ids)) == 20
        assert ids[:2] == [new["id"], ready["id"]]
        assert set(ids[2:]) <= {row["id"] for row in old}


def test_joint_open_interest_needs_every_market_on_the_same_grid(
    feed: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.research_missions import gap_coverage

    files = []
    for i, name in enumerate(("DOT", "SOL")):
        path = feed.with_name(name + ".parquet")
        pd.DataFrame(
            {
                "timestamp": pd.date_range(
                    "2025-01-01", periods=6, freq="4h", tz="UTC"
                ),
                "open_interest": [0 if i == 0 else 12] + [12 + i] * 5,
            }
        ).to_parquet(path)
        files.append(
            SimpleNamespace(
                symbol=name + "-USDT",
                timeframe="4h",
                stream="oi",
                rows=6,
                path=path,
                venue="canonical",
                source="fixture",
                market="perp",
            )
        )
    monkeypatch.setattr(lake, "enumerate_series", lambda **kw: files)
    row = _gap_row(
        "DOT/USDT and SOL/USDT 4h 2025-01-01 through 2025-01-01", ["open_interest"]
    )
    with db.get_db() as conn:
        source = planner.packet(conn, row, {}, set(), None)["options"][0]["source"]
        assert source == "coverage:DOT/USDT,SOL/USDT@4h"
        proof = tools_core.gap_sample(conn, row, source, "quant-researcher")
        assert [c["evidence"]["rows"] for c in proof["evidence"]["components"]] == [
            6,
            6,
        ]
        first, second = [c["evidence"]["grid_audit"] for c in proof["evidence"]["components"]]
        assert first == {
            "expected_utc_bars": 6,
            "distinct_opens": 6,
            "duplicate_opens": 0,
            "missing_opens": 0,
            "null_counts": {"open_interest": 0},
            "zero_counts": {"open_interest": 1},
            "negative_counts": {"open_interest": 0},
        }
        assert second["zero_counts"] == {"open_interest": 0}
        files.pop()
        with pytest.raises(gap_coverage.IncompleteCoverage) as failure:
            tools_core.gap_sample(conn, row, source, "quant-researcher")
        assert failure.value.missing == ["series:oi:SOL/USDT@4h"]


def test_refill_notices_finished_specialist_without_a_dashboard_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        tools_core,
        "gap_sample",
        lambda conn, row, source, agent: mission_evidence.gap_proof(
            source, {"bars": 6}
        ),
    )
    keys = [
        gaps.key(_gap_row(f"series:oi:{s}/USDT@4h")["id"])
        for s in ("BTC", "SOL", "ETH")
    ]
    worker._process_data_gaps()
    first = db.kv_get(keys[0])
    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE agent_tasks SET status='done',completed_at=datetime('now'),output_data=? WHERE id=?",
            (
                json.dumps({"response": "Verdict: inconclusive\nNeeds controls."}),
                first["task_id"],
            ),
        )
    last = gaps.key(_gap_row("series:oi:DOT/USDT@4h")["id"])
    worker._process_data_gaps()
    assert db.kv_get(last)["status"] == "reviewing"
    assert db.kv_get(keys[0])["status"] == "reviewing"
    with db.get_db() as conn:
        assert (
            conn.execute(
                "SELECT skeptic_status FROM brain_mission_memory WHERE mission_id=?",
                (first["child_id"],),
            ).fetchone()[0]
            == "pending"
        )
        assert (
            conn.execute(
                "SELECT count(*) FROM brain_research_missions WHERE state='active'"
            ).fetchone()[0]
            == 3
        )
