"""Automatic recovery across real local feeds and durable specialist assignments."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from forven import db, runtime_worker as worker
from forven.agents import tools_core
from forven.dataeng import lake
from forven.research_missions import (
    brain_feedback as feedback,
    brain_missions as missions,
    gap_investigation as planner,
    gap_resolution as gaps,
)
from forven.workspace import write_workspace
from tests.test_brain_missions import _gap_row, seeded_env as seeded_env
from tests.test_gap_investigation import _record, feed as feed

pytestmark = pytest.mark.usefixtures("seeded_env")


def _two_feeds(feed: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    funding = lake.enumerate_series()[0]
    path = feed.with_name("taker_volume_1h.parquet")
    pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-12-31T23:00:00", periods=22, freq="1h"),
            "taker_buy_sell_ratio": range(22),
        }
    ).to_parquet(path)
    taker = SimpleNamespace(
        **{
            **vars(funding),
            "path": path,
            "rows": 22,
            "timeframe": "1h",
            "stream": "taker",
        }
    )
    monkeypatch.setattr(lake, "enumerate_series", lambda **kw: [funding, taker])
    return path


@pytest.mark.parametrize("routing", [False, True])
def test_two_feeds_share_one_review_on_the_exact_grid(
    feed: Path, monkeypatch: pytest.MonkeyPatch, routing: bool
) -> None:
    _two_feeds(feed, monkeypatch)
    gap = _gap_row(
        "DOT/USDT 4h funding and taker 2025-01-01 through 2025-01-01"
        + (" verify historical routing" if routing else ""),
        ["funding_rate", "taker_buy_sell_ratio"],
    )
    worker._process_data_gaps()
    state = db.kv_get(gaps.key(gap["id"]))
    assert state["status"] == "reviewing", state
    proof = db.kv_get(feedback.gap_receipt_key(state["child_id"]))
    assert proof["source"] == "coverage:DOT/USDT@4h"
    first, second = proof["evidence"]["components"]
    assert (
        first["evidence"]["markets"][0]["matched_bars"]
        == second["evidence"]["markets"][0]["matched_bars"]
        == 6
    )
    assert second["evidence"]["markets"][0]["availability_delay_seconds"] == 3600
    with db.get_db() as conn:
        link = feedback.parent(conn, state["child_id"])
        assert (link.get("coverage_scope") == "local_window") is (not routing)
        assert link["gap_fingerprint"] == proof["fingerprint"]
        assert gaps._review_hold(conn, ["series:oi:DOT/USDT@4h"], {}, 3)
        assert len(gaps.listing(conn)["items"][0]["field_checks"]) == 2


def test_partial_measurement_collects_only_missing_feed_then_recovers(
    feed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.dataeng import collector

    gap = _gap_row(
        "DOT/USDT 4h 2025-01-01 through 2025-01-01",
        ["funding_rate", "taker_buy_sell_ratio"],
    )
    requests = []

    def check(conn: object, row: object, source: str, missing: str) -> str:
        requests.append(missing)
        return "stored-taker"

    monkeypatch.setattr(worker, "_gap_history_request", check)
    monkeypatch.setattr(collector, "submit_refresh", lambda **kw: {"id": "job-fixture"})
    worker._process_data_gaps()
    state = db.kv_get(gaps.key(gap["id"]))
    assert state["status"] == "collecting" and requests == ["series:taker:DOT/USDT@1h"]
    assert (
        "reason" not in state["field_checks"][0]
        and "reason" in state["field_checks"][1]
    )
    assert "task_id" not in state
    _two_feeds(feed, monkeypatch)
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO data_jobs(id,kind,title,status,created_at,updated_at) VALUES('job-fixture','refresh','Test','succeeded',datetime('now'),datetime('now'))"
        )
    db.kv_set(gaps.key(gap["id"]), {**state, "next": 0})
    worker._process_data_gaps()
    now = db.kv_get(gaps.key(gap["id"]))
    assert now["status"] == "reviewing" and not any(
        "reason" in x for x in now["field_checks"]
    )


@pytest.mark.parametrize(
    "interruption", ["none", "cancelled", "edited", "unread", "pause"]
)
def test_contradiction_only_continues_an_intact_unread_plan(interruption: str) -> None:
    for name in ("first", "other", "last"):
        write_workspace(name + ".md", "Local control source " + name)
    gap = _gap_row("Compare all dated records")
    gid = gap["id"]
    sources = ["workspace:" + s + ".md" for s in ("first", "other", "last")]
    key = gaps.key(gid)
    db.kv_set(
        key,
        gaps.changed(
            {
                "version": gap["updated_at"],
                "plan_version": gap["updated_at"],
                "plan": {"sources": sources, "reason": "Inspect the original reports."},
            },
            "pending",
            "Ready",
            0,
        ),
    )
    worker._process_data_gaps()
    initial = db.kv_get(key)
    proof = db.kv_get(feedback.gap_receipt_key(initial["child_id"]))
    with db.get_db_immediate() as conn:
        tid = initial["task_id"]
        display, agent = conn.execute(
            "SELECT display_id,agent_id FROM agent_tasks WHERE id=?", (tid,)
        ).fetchone()
        conn.execute(
            "UPDATE agent_tasks SET status='done',completed_at=datetime('now'),output_data=? WHERE id=?",
            (
                json.dumps(
                    {
                        "response": "Verdict: contradicted\nThe first source covers only one date."
                    }
                ),
                tid,
            ),
        )
        missions.sync_missions(conn)
    if interruption != "unread":
        db.log_tool_call(
            display,
            agent,
            "inspect_gap_evidence",
            {"gap_id": gid},
            json.dumps({"gap_id": gid, **proof}),
            0,
        )
    db.kv_set(key, {**initial, "next": 0})
    worker._process_data_gaps()
    assert db.kv_get(key)["stopped"]
    if interruption == "pause":
        db.kv_set("system_state", {"system_mode": "manual"})
    if interruption == "cancelled":
        with db.get_db() as conn:
            conn.execute("UPDATE agent_tasks SET status='cancelled' WHERE id=?", (tid,))
    worker._process_data_gaps()
    if interruption == "edited":
        with db.get_db() as conn:
            conn.execute("UPDATE agent_tasks SET input_data='{}' WHERE id=?", (tid,))
    worker._process_data_gaps()
    state = db.kv_get(key)
    if interruption != "none":
        assert state["task_id"] == tid
        return
    assert state["status"] == "reviewing" and state["task_id"] != tid, state
    assert state["review_sources"] == sources[1:]
    link = db.kv_get(feedback.parent_key(state["child_id"]))
    assert link["round"] == 2 and link["after_contradiction"] == initial["child_id"]
    assert db.kv_get(feedback.gap_receipt_key(initial["child_id"])) == proof


def test_registry_needs_exact_strategy_link_and_risk_reader(feed: Path) -> None:
    gap = _record()
    with db.get_db() as conn:
        conn.execute(
            "UPDATE data_gaps SET category='software_defect',title='Registry stage mismatch' WHERE id=?",
            (gap["id"],),
        )
        row = conn.execute(
            "select * from data_gaps where id=?", (gap["id"],)
        ).fetchone()
        packet = planner.packet(conn, row, {}, set(), None)
        assert any(o["source"] == "registry:S30303" for o in packet["options"])
        state, proof, _, agent = worker._probe_gap(
            conn, row, {"source": "registry:S30303"}
        )
        assert (
            agent == "risk-manager"
            and proof
            and proof["evidence"]["registry"]["symbol"] == "DOT/USDT"
        ), state
        with pytest.raises(ValueError):
            tools_core.gap_sample(conn, row, "registry:S99999", agent)


def _index(path: Path, asset: str, price: float) -> SimpleNamespace:
    field = f"iv_{asset.lower()}"
    filename = path.with_name(f"dvol_{asset.lower()}_1h.parquet")
    pd.DataFrame(
        {
            "timestamp": pd.date_range(
                "2024-12-31T23:00:00", periods=22, freq="1h", tz="UTC"
            ),
            field: [price] * 21 + [999.0],
        }
    ).to_parquet(filename)
    return SimpleNamespace(
        path=filename,
        stream="iv",
        symbol=asset,
        venue="deribit:index",
        timeframe="1h",
        rows=22,
        market="index",
        source="deribit",
    )


@pytest.mark.parametrize("field", ["funding_rate", "iv_btc"])
def test_combined_claim_requires_specialist_skeptic_and_brain(
    feed: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    import asyncio
    from unittest.mock import AsyncMock
    from forven import reporter
    from forven.agents import runner, tools_brain
    from tests.test_brain_missions import _decision

    _two_feeds(feed, monkeypatch)
    if field == "iv_btc":
        files = [*lake.enumerate_series(), _index(feed, "BTC", 48)]
        monkeypatch.setattr(lake, "enumerate_series", lambda **kw: files)
    monkeypatch.setattr(missions, "SKEPTIC_SETTLE_SECONDS", 0)
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda _: True)
    monkeypatch.setattr(runner, "append_workspace", lambda *args: None)
    monkeypatch.setattr(reporter, "broadcast_agent_task", AsyncMock())
    gid = _gap_row(
        "DOT/USDT 4h 2025-01-01 through 2025-01-01",
        [field, "taker_buy_sell_ratio"],
    )["id"]
    worker._process_data_gaps()
    key = gaps.key(gid)
    (task,) = db.claim_pending_agent_tasks("quant-researcher")
    events = []

    async def respond(
        provider: str, model: str, messages: list, system: str, **kw: object
    ) -> tuple[str, dict]:
        if kw["agent_id"] == "quant-researcher":
            evidence = json.loads(
                await runner._execute_tool("inspect_gap_evidence", {"gap_id": gid})
            )
            assert len(evidence["evidence"]["components"]) == 2
            assert set(evidence["evidence"]["fields"]) == {field, "taker_buy_sell_ratio"}
            events.append("specialist")
            return "Verdict: supported\nBoth series cover the six requested opens.", {}
        data = json.loads(messages[0]["content"])
        assert data["evidence_request"]["coverage_scope"] == "local_window"
        assert len(data["primary_evidence"]["evidence"]["components"]) == 2
        events.append("brain")
        return _decision(
            data["mission_id"],
            disposition="limited_use",
            collect_more="no",
            evidence_source="unavailable",
            gap_verdict="verified",
            quote="Both fields match the six timestamps.",
            reason=f"{gid} has matching local coverage for all six requested timestamps.",
            effect="Only use the local coverage finding.",
        ), {}

    async def assess(packet: dict) -> tuple[str, str, str]:
        assert packet["read_receipts"][0]["primary"]
        assert len(packet["primary_evidence"]["evidence"]["components"]) == 2
        events.append("skeptic")
        return "reviewed", "Both fields match the six timestamps.", "test-model"

    monkeypatch.setattr(runner, "_call_with_tools", respond)
    monkeypatch.setattr(tools_brain, "_assess_skeptic_packet", assess)
    result = asyncio.run(
        runner.run_agent_task(
            {"id": "quant-researcher", "model": "openai", "model_id": "gpt-6.2-sol"},
            task,
        )
    )
    assert "six requested" in result.get("response", ""), result
    asyncio.run(worker.process_brain_tasks_once())
    assert db.kv_get(key)["status"] == "reviewing"
    asyncio.run(worker.process_brain_tasks_once())
    assert events == ["specialist", "skeptic", "brain"]
    assert db.kv_get(key)["status"] == "resolved"


def test_empty_search_reopens_only_for_a_new_record(feed: Path) -> None:
    gap = _record()
    key = gaps.key(gap["id"])
    with db.get_db() as conn:
        row = conn.execute(
            "SELECT * FROM data_gaps WHERE id=?", (gap["id"],)
        ).fetchone()
        offered = planner.inventory(
            planner.packet(conn, row, {}, set(), None)["options"]
        )
        hid = conn.execute(
            "SELECT hypothesis_id FROM strategies WHERE id='S30303'"
        ).fetchone()[0]
    state = gaps.changed(
        {
            "version": gap["updated_at"],
            "plan_version": gap["updated_at"],
            "plan_inventory": offered,
            "plan_task_id": 211,
            "plan": {"sources": [], "reason": "No linked documents."},
        },
        "operator",
        "No linked documents.",
        0,
    )
    db.kv_set(key, state)
    worker._process_data_gaps()
    assert db.kv_get(key)["status"] == "operator"
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO hypothesis_artifacts(id,hypothesis_id,source_type,source_title,source_ref,
                  claimed_edge,implementation_summary,cached_content) VALUES('HAT-new',?,'source','Proof','ref','a','b','Original report')""",
            (hid,),
        )
    db.kv_set(key, {**db.kv_get(key), "next": 0})
    worker._process_data_gaps()
    assert db.kv_get(key)["status"] == "investigating"
    worker._enqueue_gap_investigation()
    assert gap["id"] in db.kv_get(planner.QUEUE)["ids"]


def test_old_field_mismatch_gets_one_new_combined_option(feed: Path) -> None:
    gap = _gap_row(
        "DOT/USDT 4h from 2025-01-01 through 2025-01-01",
        ["funding_rate", "taker_buy_sell_ratio"],
    )
    key = gaps.key(gap["id"])
    state = gaps.changed(
        {
            "version": gap["updated_at"],
            "plan_version": gap["updated_at"],
            "plan": {
                "sources": ["aligned:taker:DOT/USDT@4h"],
                "reason": "Check the local records.",
            },
        },
        "operator",
        "The native feed cannot supply all requested fields.",
    )
    db.kv_set(key, state)
    with db.get_db() as conn:
        (row,) = planner.select_batch(conn)
        options = planner.packet(conn, row, state, set(), None)["options"]
        assert [opt["source"] for opt in options] == ["coverage:DOT/USDT@4h"]
    db.kv_set(key, {**state, "plan_revision": 2})
    with db.get_db() as conn:
        assert not planner.select_batch(conn)


def test_waiting_skeptic_frees_one_specialist_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.research_missions import mission_evidence

    monkeypatch.setattr(
        tools_core,
        "gap_sample",
        lambda conn, row, source, agent: mission_evidence.gap_proof(
            source, {"bars": 6}
        ),
    )
    keys = [
        gaps.key(_gap_row(f"series:ohlcv:{symbol}/USDT@4h")["id"])
        for symbol in ("BTC", "SOL", "ETH")
    ]
    worker._process_data_gaps()
    first = db.kv_get(keys[0])
    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE agent_tasks SET status='done',completed_at=datetime('now'),output_data=? WHERE id=?",
            (
                json.dumps(
                    {"response": "Verdict: inconclusive\nMissing original baseline."}
                ),
                first["task_id"],
            ),
        )
        missions.sync_missions(conn)
        assert missions.active_summary(conn)["active"] == 2
        assert gaps._review_hold(conn, ["series:ohlcv:BTC/USDT@4h"], {}, 3)
    fourth = _gap_row("series:ohlcv:DOT/USDT@4h")
    worker._process_data_gaps()
    assert db.kv_get(gaps.key(fourth["id"]))["status"] == "reviewing"
    with db.get_db() as conn:
        assert missions.active_summary(conn)["active"] == 3
        assert gaps.listing(conn, "reviewing")["total"] == 4
