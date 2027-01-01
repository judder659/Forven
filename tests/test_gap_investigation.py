"""Exercise the real private Brain worker and time-aware evidence reads on an isolated profile."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pandas as pd
import pytest
from fastapi import Response

from forven import billing_guard, data, db, runtime_worker as worker
from forven.agents import runner, tools_core
from forven.dataeng import lake
from forven.hypotheses import create_hypothesis, record_data_gap
from forven.research_missions import gap_alignment, gap_investigation as planner, gap_resolution as gaps
from forven.routers.research_missions import list_brain_gaps
from tests.test_brain_missions import seeded_env as seeded_env

pytestmark = pytest.mark.usefixtures("seeded_env")


def _record() -> dict:
    hypothesis = create_hypothesis(
        title="Confirm funding history",
        market_thesis="Funding leads price reversal.",
        mechanism="Check the latest published rate before each bar.",
        why_now=None,
        lane="exploration",
        source_type="agent_original",
        origin_agent_id="quant-researcher",
        origin_role="quant-researcher",
        origin_model="fixture",
        origin_model_id="fixture",
        target_assets=["DOT/USDT"],
        target_timeframes=["4h"],
    )
    with db.get_db_immediate() as conn:
        conn.execute(
            "INSERT INTO strategies(id,name,symbol,timeframe,hypothesis_id) VALUES(?,?,?,?,?)",
            ("S30303", "Test funding", "DOT/USDT", "4h", hypothesis["id"]),
        )
    return record_data_gap(
        title="Check missing enrichment",
        category="missing_enrichment",
        missing_dataset="Missing funding from 2025-01-01 through 2025-01-01",
        missing_fields=["funding_rate"],
        linked_strategy_id="S30303",
    )


@pytest.fixture
def feed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "history.parquet"
    pd.DataFrame(
        {
            "timestamp": pd.to_datetime(
                [
                    "2024-12-31T16:00:00.000Z",
                    "2025-01-01T00:00:00.005Z",
                    "2025-01-01T08:00:00.000Z",
                    "2025-01-01T16:00:00.000Z",
                    "2025-01-02T00:00:00.000Z",
                ]
            ),
            "funding_rate": [0.1, 0.2, 0.3, 0.4, 99],
        }
    ).to_parquet(path)
    store = SimpleNamespace(
        path=path,
        stream="funding",
        timeframe="8h",
        source="fixture",
        market="perp",
        rows=5,
        venue="canonical",
        symbol="DOT-USDT",
    )
    monkeypatch.setattr(lake, "enumerate_series", lambda **kw: [store])
    monkeypatch.setattr(
        data,
        "read_lake_frame",
        lambda *a, **kw: pd.DataFrame({"timestamp": pd.date_range("2025-01-01", periods=6, tz="UTC", freq="4h")}),
    )
    monkeypatch.setattr(tools_core, "_mission_cutoff", lambda: None)
    monkeypatch.setattr(worker, "_bot_runtime_active", lambda: False)
    monkeypatch.setattr(worker, "ensure_brain_keepalive", lambda: False)
    return path


@pytest.mark.parametrize("hold", ["manual", "paused", "generation_paused", "brain", "supervised", "budget"])
def test_legacy_operator_gap_stays_visible_while_automatic_investigations_are_held(
    hold: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gap = _record()
    key = gaps.key(gap["id"])
    original = gaps.changed({"version": gap["updated_at"]}, "operator", gaps._UNAVAILABLE, 86400)
    db.kv_set(key, original)
    if hold == "budget":
        monkeypatch.setattr(billing_guard, "check_daily_cost_cap", lambda: (False, "over cap"))
    elif hold == "supervised":
        monkeypatch.setenv("FORVEN_SUPERVISED_PAPER", "1")
    elif hold == "brain":
        with db.get_db() as conn:
            conn.execute("UPDATE agents SET enabled=0 WHERE id='brain'")
    else:
        db.kv_set("system_state", {"system_mode": "manual"} if hold == "manual" else {"system_mode": "auto", hold: True})

    worker._enqueue_gap_investigation()
    page = list_brain_gaps(Response(), status="operator")
    assert page["total"] == page["counts"]["operator"] == 1
    assert page["items"][0]["reason"] == original["reason"]
    assert page["items"][0]["plan_task_id"] is None
    assert list_brain_gaps(Response(), status="investigating")["total"] == 0
    assert db.kv_get(key) == original and not db.kv_get(planner.QUEUE)


def test_planner_inherits_scope_and_assigns_a_fingerprinted_read(
    feed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gap = _record()
    gid = gap["id"]
    key = gaps.key(gid)
    db.kv_set(key, gaps.changed({"version": gap["updated_at"]}, "operator", gaps._UNAVAILABLE, 86400))
    with db.get_db() as conn:
        # Storage by itself has no authority to assume the worker can run.
        assert gaps.listing(conn, status="operator")["total"] == 1
    page = list_brain_gaps(Response(), status="investigating")
    assert page["counts"]["investigating"] == page["total"] == 1
    assert page["items"][0]["id"] == gid
    with monkeypatch.context() as limits:
        limits.setattr(billing_guard, "check_daily_cost_cap", lambda: (False, "over cap"))
        worker._enqueue_gap_investigation()
    assert not db.kv_get(planner.QUEUE)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: worker._enqueue_gap_investigation(), range(2)))
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM tasks WHERE type='brain_invoke'").fetchone()[0] == 1

    async def model(provider: str, model: str, messages: list, system: str, **kwargs: object) -> tuple[str, dict]:
        assert not kwargs["tools"] and kwargs["agent_id"] == "brain"
        (packet,) = json.loads(messages[0]["content"])["gaps"]
        assert packet["id"] == gid and packet["links"][0]["strategy"] == "S30303"
        assert packet["links"][1]["hypothesis"].startswith("HYP-")
        choice = next(o["number"] for o in packet["options"] if o["source"] == "aligned:funding:DOT/USDT@4h")
        return json.dumps(
            {
                "plans": [
                    {"id": gid, "choices": [choice], "reason": "Match published funding to the actual bar opens."}
                ]
            }
        ), {}

    monkeypatch.setattr(runner, "_call_with_tools", model)
    assert asyncio.run(worker.process_brain_tasks_once()) == 1
    saved = db.kv_get(key)
    assert saved["status"] == "pending" and saved["plan"]["sources"] == ["aligned:funding:DOT/USDT@4h"], saved
    assert asyncio.run(worker.process_brain_tasks_once()) == 0
    saved = db.kv_get(key)
    assert saved["status"] == "reviewing" and saved["fingerprint"], saved
    with db.get_db() as conn:
        task = json.loads(
            conn.execute("SELECT input_data FROM agent_tasks WHERE id=?", (saved["task_id"],)).fetchone()[0]
        )
    assert task["evidence_request"]["investigation"] == saved["plan"]
    assert task["mission_evidence"]["tool"] == "inspect_gap_evidence"
    assert not saved.get("decision_id")


def test_alignment_never_rounds_print_time_back_or_crosses_holdout(feed: Path) -> None:
    gid = _record()["id"]
    with db.get_db() as conn:
        gap = conn.execute("SELECT * FROM data_gaps WHERE id=?", (gid,)).fetchone()

    def inspect(cutoff: object = None) -> dict:
        return gap_alignment.inspect("aligned:funding:DOT/USDT@4h", gap, data, lake, cutoff, gaps.STREAM_FIELDS)

    report = inspect()["markets"][0]
    assert report["bars"] == report["matched_bars"] == 6 and report["distinct_readings"] == 4
    assert report["unmatched_bars"] == report["future_observations"] == 0
    assert report["null_counts"] == {"funding_rate": 0}
    assert report["last_bar_open"].startswith("2025-01-01T20:00")
    assert report["first_available"].startswith("2024-12-31T16:00") and report["maximum"]["funding_rate"] == 0.4
    with pytest.raises(ValueError, match="held out"):
        inspect(pd.Timestamp("2025-01-01T23:59:00Z"))
    pd.read_parquet(feed).drop(index=2).to_parquet(feed)
    with pytest.raises(FileNotFoundError):
        inspect()


def test_no_provider_selected_paths_or_cross_gap_references() -> None:
    packets = [{"id": "GAP-1", "options": [{"source": "strategy:S30303"}]}]
    for invalid in [["workspace:secrets"], [2], [1, 1], [True], [-1]]:
        with pytest.raises(ValueError):
            planner.validate(
                json.dumps({"plans": [{"id": "GAP-1", "choices": invalid, "reason": "Selected another record."}]}),
                packets,
            )


def test_operator_override_wins_during_planning(feed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gap = _record()
    gid = gap["id"]
    worker._process_data_gaps()
    worker._enqueue_gap_investigation()
    with db.kv_write_scope() as conn:
        gaps.supply(conn, gid, "workspace:regimes.md", gap["updated_at"])
    call = AsyncMock()
    monkeypatch.setattr(runner, "_call_with_tools", call)
    assert asyncio.run(worker.process_brain_tasks_once()) == 1
    assert not call.await_count
    assert db.kv_get(gaps.key(gid))["override"] == "workspace:regimes.md"


def test_automatic_plan_tries_next_source_after_a_failed_read(feed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gap = _record()
    gid = gap["id"]

    async def model(provider: str, model: str, messages: list, system: str, **kwargs: object) -> tuple[str, dict]:
        (packet,) = json.loads(messages[0]["content"])["gaps"]
        numbers = {o["source"]: o["number"] for o in packet["options"]}
        return json.dumps(
            {
                "plans": [
                    {
                        "id": gid,
                        "choices": [numbers["strategy:S30303"], numbers["aligned:funding:DOT/USDT@4h"]],
                        "reason": "Check strategy definition and then native history.",
                    }
                ]
            }
        ), {}

    monkeypatch.setattr(runner, "_call_with_tools", model)
    monkeypatch.setattr(tools_core, "_tool_read_strategy_source", lambda *args: "No strategy source.")
    poll = worker.process_brain_tasks_once
    assert asyncio.run(poll()) == 1
    assert asyncio.run(poll()) == 0
    state = db.kv_get(gaps.key(gid))
    assert state["status"] == "pending" and state["plan_index"] == 1
    assert asyncio.run(poll()) == 0
    assert db.kv_get(gaps.key(gid))["status"] == "reviewing"


def test_plan_with_no_leads_holds_without_duplicate_spend(feed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gap = _record()
    gid = gap["id"]
    reason = "Historical route was never stored. Supply the original run receipt."
    model = AsyncMock(return_value=(json.dumps({"plans": [{"id": gid, "choices": [], "reason": reason}]}), {}))
    monkeypatch.setattr(runner, "_call_with_tools", model)
    assert asyncio.run(worker.process_brain_tasks_once()) == 1
    state = db.kv_get(gaps.key(gid))
    assert state["status"] == "operator" and state["reason"] == reason
    db.kv_set(gaps.key(gid), {**state, "next": 0})
    db.kv_set(planner.QUEUE, {**db.kv_get(planner.QUEUE), "next": 0})
    assert asyncio.run(worker.process_brain_tasks_once()) == 0
    assert model.await_count == 1
    with db.get_db() as conn:
        assert not planner.select_batch(conn)


def test_hourly_buckets_are_invisible_until_close(feed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = feed.with_name("taker_volume_1h.parquet")
    pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-12-31T23:00:00", periods=22, freq="1h"),
            "taker_buy_sell_ratio": range(22),
        }
    ).to_parquet(path)
    store = SimpleNamespace(
        path=path,
        stream="taker",
        timeframe="1h",
        source="fixture",
        market="perp",
        rows=22,
        venue="canonical",
        symbol="DOT-USDT",
    )
    monkeypatch.setattr(lake, "enumerate_series", lambda **kw: [store])
    row = {
        "title": "Taker observations",
        "missing_fields": '["taker_buy_sell_ratio"]',
        "missing_dataset": "2025-01-01 through 2025-01-01",
        "why_it_matters": "",
    }
    report = gap_alignment.inspect("aligned:taker:DOT/USDT@4h", row, data, lake, None, gaps.STREAM_FIELDS)
    item = report["markets"][0]
    assert item["last"]["taker_buy_sell_ratio"] == 20 and item["max_age_seconds"] == 0


def test_native_collector_never_forces_an_ineligible_series(feed: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.dataeng import collector

    row = SimpleNamespace(
        stream="funding",
        venue="canonical",
        symbol="DOT-USDT",
        timeframe="8h",
        frozen=True,
        delisted=False,
        id="funding:canonical:DOT-USDT:8h",
    )
    monkeypatch.setattr(collector, "collector_settings", lambda: {"enabled": True})
    monkeypatch.setattr(collector, "build_queue", lambda _: [SimpleNamespace(row=row)])
    monkeypatch.setattr(collector, "get_snapshot", lambda: None)
    assert worker._gap_collection("aligned:funding:DOT/USDT@4h") is None
    row.frozen = False
    assert worker._gap_collection("aligned:funding:DOT/USDT@4h") == row.id
