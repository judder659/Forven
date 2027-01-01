"""Bounded evidence windows, automatic acquisition and recovery of old reviews."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pyarrow.parquet as pq
import pytest

from forven import data, db, runtime_worker as worker
from forven.agents import tools_core
from forven.dataeng import collector
from forven.research_missions import (
    brain_feedback,
    brain_missions,
    gap_alignment,
    gap_resolution as gaps,
    gap_windows,
)
from tests.test_brain_missions import _gap_row
from tests.test_brain_missions import seeded_env as seeded_env
from tests.test_gap_investigation import feed as feed

pytestmark = pytest.mark.usefixtures("seeded_env")


def _window(text: str) -> tuple[pd.Timestamp, pd.Timestamp, str]:
    return gap_windows.bounds(
        {"title": text, "created_at": "2026-12-01T00:00Z"},
        pd.Timedelta(hours=4),
        pd.Timestamp("2026-10-01", tz="UTC"),
        diagnostic=True,
    )


@pytest.mark.parametrize(
    "arrow", [" -> ", "->", "→", "=>", "..", "–", "—", " - ", " through "]
)
def test_historical_window_is_never_replaced_by_a_recent_sample(arrow: str) -> None:
    start, end, label = _window(f"2023-07-02{arrow}2026-06-30 quick-screen window")
    assert str(start.date()) == "2023-07-02" and str(end.date()) == "2026-07-01"
    assert label == "requested inclusive dates"


def test_month_count_cutoff_and_ambiguous_windows() -> None:
    assert _window("2024-07..2026-06") == _window("2024-07-01 -> 2026-06-30")
    assert _window("IS 2024-07-01->2025-11-23, OOS 2025-11-24->2026-06-30") == _window(
        "2024-07..2026-06"
    )
    start, end, label = _window("720 closed bars")
    assert end - start == pd.Timedelta(hours=720 * 4) and label == "requested bar count"
    for text in (
        "2026-01-01→2026-12-01",
        "2025-02-01..2025-01-01",
        "full backtest window",
        "2024-01-01..2024-02-01 and 2025-01-01..2025-02-01",
    ):
        with pytest.raises(ValueError):
            _window(text)


def test_market_basis_requires_matching_metadata(feed: Path) -> None:
    table = pq.read_table(feed)
    metadata = {
        b"forven_source": b"binanceusdm",
        b"forven_symbol": b"DOT-USDT",
        b"forven_stream": b"funding",
    }
    file = SimpleNamespace(path=feed, market=None, source="binanceusdm")
    assert gap_alignment.provenance(file, "DOT-USDT", "funding", data)["market"] is None
    pq.write_table(table.replace_schema_metadata(metadata), feed)
    proof = gap_alignment.provenance(file, "DOT-USDT", "funding", data)
    assert (
        proof["market"] == "perp" and proof["canonical_instrument"] == "DOT/USDT:USDT"
    )
    assert "mapping" in proof["market_basis"]
    with pytest.raises(ValueError, match="identity"):
        gap_alignment.provenance(file, "BTC-USDT", "funding", data)


def test_history_job_for_missing_start_then_real_reprobe(
    feed: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.api_domains import data_ops

    original = pd.read_parquet(feed)
    original.iloc[2:].to_parquet(feed)
    gap = _gap_row(
        "DOT/USDT 4h funding_rate 2025-01-01 -> 2025-01-01", ["funding_rate"]
    )
    key = gaps.key(gap["id"])
    sid = "funding:canonical:DOT-USDT:8h"
    row = SimpleNamespace(
        stream="funding",
        refresher="funding",
        venue="canonical",
        symbol="DOT-USDT",
        timeframe="8h",
        id=sid,
        frozen=False,
        delisted=False,
        file=SimpleNamespace(first_ms=1735718400000, market=None, source="binanceusdm"),
    )
    snapshot = SimpleNamespace(
        by_id=lambda: {sid: row}, now=pd.Timestamp("2026-01-01", tz="UTC")
    )
    monkeypatch.setattr(collector, "get_snapshot", lambda **kw: snapshot)
    monkeypatch.setattr(collector, "collector_settings", lambda: {"enabled": True})
    monkeypatch.setattr(collector, "build_queue", lambda snapshot: [])
    monkeypatch.setattr(data, "history_source", lambda: "binance")
    jobs = []
    monkeypatch.setattr(
        data_ops,
        "submit_history_extend",
        lambda **kw: jobs.append(kw) or {"id": "history-1"},
    )
    worker._process_data_gaps()
    saved = db.kv_get(key)
    assert saved["status"] == "collecting" and saved["job_id"] == "history-1", saved
    assert jobs[0]["series"] == [
        {
            "symbol": "DOT-USDT",
            "stream": "funding",
            "timeframe": "8h",
            "venue": "canonical",
        }
    ]
    assert jobs[0]["origin"] == "brain"
    with db.get_db_immediate() as conn:
        conn.execute(
            "INSERT INTO data_jobs(id,kind,title,status,created_at,updated_at) "
            "VALUES ('history-1','history_extend','Test','succeeded',datetime('now'),datetime('now'))"
        )
    original.to_parquet(feed)
    db.kv_set(key, {**saved, "next": 0})
    worker._process_data_gaps()
    result = db.kv_get(key)
    assert len(jobs) == 1 and result["status"] == "reviewing", result
    assert result["source"] == "aligned:funding:DOT/USDT@4h"
    for flag in ("frozen", "delisted"):
        setattr(row, flag, True)
        assert not collector.history_eligible(
            sid, snapshot, *_window("2025-01-01..2025-01-01")[:2]
        )
        setattr(row, flag, False)
    monkeypatch.setattr(
        collector,
        "_load_series_state",
        lambda: {sid: {"retry_at": "2026-01-02T00:00Z"}},
    )
    assert not collector.history_eligible(
        sid, snapshot, *_window("2025-01-01..2025-01-01")[:2]
    )


@pytest.mark.parametrize(
    "outcome", ["blocked", "contradicted", "cancelled", "unchanged"]
)
def test_recheck_requires_a_completed_audited_read_and_better_evidence(
    outcome: str,
    feed: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gap = _gap_row(
        "DOT/USDT 4h funding_rate 2025-01-01 -> 2025-01-01", ["funding_rate"]
    )
    key = gaps.key(gap["id"])
    source = "aligned:funding:DOT/USDT@4h"
    real = tools_core.gap_sample
    with monkeypatch.context() as patch:

        def earlier(
            conn: sqlite3.Connection, row: sqlite3.Row, source: str, agent: str
        ) -> dict:
            from forven.research_missions.mission_evidence import gap_proof

            proof = real(conn, row, source, agent)
            if outcome != "unchanged":
                proof["evidence"]["window"] = "bounded 90-day diagnostic only"
            return gap_proof(source, proof["evidence"])

        patch.setattr(tools_core, "gap_sample", earlier)
        worker._process_data_gaps()
    state = db.kv_get(key)
    assert state["source"] == source
    mid, tid = state["child_id"], state["task_id"]
    proof = db.kv_get(brain_feedback.gap_receipt_key(mid))
    with db.get_db_immediate() as conn:
        display, agent = conn.execute(
            "SELECT display_id,agent_id FROM agent_tasks WHERE id=?", (tid,)
        ).fetchone()
        verdict = "blocked" if outcome == "unchanged" else outcome
        conn.execute(
            "UPDATE agent_tasks SET status='done',completed_at=datetime('now'),output_data=? WHERE id=?",
            (
                json.dumps(
                    {
                        "response": f"Verdict: {verdict}\nInsufficient historical coverage."
                    }
                ),
                tid,
            ),
        )
        brain_missions.sync_missions(conn)
        if outcome == "cancelled":
            conn.execute("UPDATE agent_tasks SET status='cancelled' WHERE id=?", (tid,))
    db.log_tool_call(
        display,
        agent,
        "inspect_gap_evidence",
        {"gap_id": gap["id"]},
        json.dumps({"gap_id": gap["id"], **proof}),
        0,
    )
    db.kv_set(key, gaps.changed(state, "operator", "Check evidence.", stopped=True))
    if outcome == "blocked":
        with monkeypatch.context() as patch:
            patch.setattr(gaps, "_review_hold", lambda *args: "No free slot.")
            worker._process_data_gaps()
        delayed = db.kv_get(key)
        assert delayed["status"] == "operator" and delayed["watch_ready"]
        other = _gap_row("Other gap")
        db.kv_set(
            gaps.key(other["id"]),
            {
                **delayed,
                "version": other["updated_at"],
                "watch_ready": False,
                "watch_after": 0,
            },
        )
        db.kv_set(key, {**delayed, "watch_after": 1})
    worker._process_data_gaps()
    after = db.kv_get(key)
    if outcome in {"cancelled", "unchanged"}:
        assert after["status"] == "operator" and after["child_id"] == mid
    else:
        assert after["status"] == "reviewing" and after["recheck_of"] == mid, after
        assert after["task_id"] != tid and len(after["seen"]) == 2
        with db.get_db() as conn:
            link = brain_feedback.parent(conn, after["child_id"])
            assert brain_feedback.current_parent(conn, after["child_id"], link)


def test_linked_window_requires_matching_eligible_result(feed: Path) -> None:
    from tests.test_gap_investigation import _record

    _record()
    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE data_gaps SET missing_dataset='DOT/USDT 4h full backtest window'"
        )
        row = conn.execute(
            "SELECT * FROM data_gaps WHERE missing_dataset LIKE 'DOT/USDT%'"
        ).fetchone()
        source = "aligned:funding:DOT/USDT@4h"
        with pytest.raises(ValueError, match="exact start"):
            tools_core.gap_sample(conn, row, source, "quant-researcher")
        conn.execute("""
            INSERT INTO backtest_results(result_id,strategy_id,symbol,timeframe,start_date,end_date,metrics_json,created_at)
            VALUES('saved-dot','S30303','DOT/USDT','4h','2025-01-01T00:00Z','2025-01-01T20:00Z','{"total_trades":3}','2025-01-02')
        """)
        proof = tools_core.gap_sample(conn, row, source, "quant-researcher")["evidence"]
        assert (
            proof["window"] == "linked result window"
            and proof["markets"][0]["matched_bars"] == 6
        )
        with pytest.raises(ValueError, match="eligible dated"):
            gap_windows.scoped_row(conn, row, source, pd.Timestamp("2025-01-01T12:00Z"))
        conn.execute(
            "UPDATE backtest_results SET symbol='ETH/USDT' WHERE result_id='saved-dot'"
        )
        with pytest.raises(ValueError, match="exact start"):
            tools_core.gap_sample(conn, row, source, "quant-researcher")


def test_scoped_metrics_job_preserves_other_rows_and_honours_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven import data_manager, system_mode_policy
    from forven.api_domains import data_ops
    from forven.binance_vision import bv_client
    from forven.dataeng import jobs

    gap = _gap_row(
        "DOT/USDT 4h taker_buy_sell_ratio 2025-01-01 -> 2025-01-01",
        ["taker_buy_sell_ratio"],
    )
    path = tmp_path / "taker.parquet"
    ts = pd.date_range("2025-01-01", periods=3, tz="UTC", freq="1h")
    col = "taker_buy_sell_ratio"
    data_manager._save_stream_parquet(
        pd.DataFrame({"timestamp": ts[:1], col: [10.0]}),
        path,
        "taker_volume",
        "DOT-USDT",
    )
    sid = "taker:canonical:DOT-USDT:1h"
    row = SimpleNamespace(
        stream="taker",
        refresher="taker",
        venue="canonical",
        symbol="DOT-USDT",
        timeframe="1h",
        id=sid,
        frozen=False,
        delisted=False,
        lane="binance",
        file=SimpleNamespace(
            path=path, first_ms=ts[0].value // 10**6, market=None, source="binanceusdm"
        ),
    )
    snapshot = SimpleNamespace(
        by_id=lambda: {sid: row}, now=pd.Timestamp("2026-01-01", tz="UTC")
    )
    monkeypatch.setattr(collector, "get_snapshot", lambda **kw: snapshot)
    monkeypatch.setattr(
        collector,
        "collector_settings",
        lambda: {"enabled": True, "max_requests_per_minute": 60},
    )
    monkeypatch.setattr(data, "history_source", lambda: "binance")
    monkeypatch.setattr(bv_client, "probe_start_date", lambda *a: (2024, 1))
    requests = []
    monkeypatch.setattr(
        bv_client, "_fetch_zip_csv", lambda url: requests.append(url) or b"fixture"
    )
    monkeypatch.setattr(
        bv_client,
        "_parse_metrics_multi",
        lambda *a: {"taker": pd.DataFrame({"timestamp": ts, col: [99.0, 2.0, 3.0]})},
    )
    request = {
        "series": sid,
        "gap": gap["id"],
        "version": gap["updated_at"],
        "start": ts[0].isoformat(),
        "end": ts[2].isoformat(),
    }
    queued = []
    monkeypatch.setattr(
        jobs,
        "submit_registered",
        lambda kind, params, **kw: queued.append((params, kw)),
    )
    data_ops.submit_gap_history(request)
    params, kw = queued[0]
    assert kw["series"][0]["stream"] == "taker" and kw["origin"] == "brain"
    ctx = SimpleNamespace(check_cancel=lambda: None)
    runner = data_ops._history_runner(params)
    monkeypatch.setattr(
        system_mode_policy, "brain_feedback_allowed", lambda conn: False
    )
    with pytest.raises(jobs.JobCancelled):
        runner(ctx)
    assert not requests
    monkeypatch.setattr(system_mode_policy, "brain_feedback_allowed", lambda conn: True)
    assert runner(ctx)["series"] == sid
    assert len(requests) == 1 and "2025-01-01" in requests[0]
    assert pd.read_parquet(path)[col].tolist() == [10.0, 2.0]


def test_cancelled_history_job_exhausts_collection_without_reopening() -> None:
    gap = _gap_row(
        "DOT/USDT 4h funding_rate 2025-01-01 -> 2025-01-01", ["funding_rate"]
    )
    key = gaps.key(gap["id"])
    with db.get_db_immediate() as conn:
        conn.execute(
            "INSERT INTO data_jobs(id,kind,title,status,created_at,updated_at) "
            "VALUES ('history-stop','history_extend','Test','cancelled',datetime('now'),datetime('now'))"
        )
    db.kv_set(
        key,
        {
            "status": "collecting",
            "version": gap["updated_at"],
            "source": "aligned:funding:DOT/USDT@4h",
            "watch_job": True,
            "stopped": True,
            "attempts": 1,
            "job_id": "history-stop",
            "next": 0,
        },
    )
    worker._process_data_gaps()
    saved = db.kv_get(key)
    assert saved["status"] == "operator" and saved["attempts"] == gaps.MAX_JOBS
    assert not saved["watch_job"] and "cancelled" in saved["reason"]
    worker._process_data_gaps()
    assert saved == db.kv_get(key)


def test_archive_cap_skips_complete_days_and_only_fetches_missing_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forven.binance_vision import bv_client

    requests = []
    monkeypatch.setattr(bv_client, "probe_start_date", lambda *a: (2024, 1))
    monkeypatch.setattr(bv_client, "_fetch_zip_csv", lambda url: requests.append(url))
    ts = pd.date_range("2025-01-01", periods=24, tz="UTC", freq="1h")
    path = tmp_path / "taker.parquet"
    bv_client.backfill_metrics(
        "DOT-USDT",
        [],
        oi_paths={},
        lsr_path=path,
        taker_path=path,
        load_fn=lambda p: pd.DataFrame({"timestamp": ts}),
        save_fn=lambda *a: pytest.fail("unexpected write"),
        only="taker",
        interval=(ts[0], ts[0] + pd.Timedelta(days=150)),
    )
    assert len(requests) == 90 and "2025-01-02" in requests[0]


def test_unverified_interruption_releases_slot_without_replay(feed: Path) -> None:
    gap = _gap_row(
        "DOT/USDT 4h funding_rate 2025-01-01 -> 2025-01-01", ["funding_rate"]
    )
    worker._process_data_gaps()
    key = gaps.key(gap["id"])
    saved = db.kv_get(key)
    tid = saved["task_id"]
    with db.get_db_immediate() as conn:
        conn.execute(
            "UPDATE agent_tasks SET status='interrupted',completed_at=datetime('now') WHERE id=?",
            (tid,),
        )
        assert brain_missions.sync_missions(conn) == 0
        conn.execute(
            """
            INSERT INTO agent_call_reservations (id,task_id,agent_id,provider,model_id,requested_at,capped,state,reason,updated_at)
            VALUES('unconfirmed',?,'quant-researcher','openai','fixture',datetime('now'),0,'unverified','response_interrupted',datetime('now'))
        """,
            (tid,),
        )
        assert brain_missions.sync_missions(conn) == 1
        assert brain_missions.active_summary(conn)["active"] == 0
        assert (
            conn.execute(
                "SELECT status FROM agent_tasks WHERE id=?", (tid,)
            ).fetchone()[0]
            == "interrupted"
        )
        assert (
            conn.execute(
                "SELECT state FROM agent_call_reservations WHERE task_id=?", (tid,)
            ).fetchone()[0]
            == "unverified"
        )
    db.kv_set(key, {**saved, "next": 0})
    worker._process_data_gaps()
    worker._process_data_gaps()
    held = db.kv_get(key)
    assert held["status"] == "operator" and held["stopped"] and held["task_id"] == tid
