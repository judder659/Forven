"""Tests for Phase 5: live-to-discovery feedback loop without holdout leakage."""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd
import pytest

from forven import creation_markets, discovery as d, live_attribution, scheduler, strategy_creation as creation
from forven.creation_research import (
    EXPLORATION_FLOOR_SHARE,
    LIVE_ATTRIBUTION_SUMMARY_KEY,
    MIN_LIVE_DECAY_COUNT,
    QUESTIONS,
    assign_questions,
    empty_discovery_feedback,
    load_discovery_feedback,
)
from forven.db import get_db, kv_get, kv_set
from forven.research_holdout import current_cutoff, normalize_settings

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
END = pd.Timestamp("2025-07-01", tz="UTC")
MARKETS = ("BTC/USDT", "ETH/USDT", "SOL/USDT", "ADA/USDT")
COSTS = {"fee_bps": 4.5, "slippage_bps": 2.0}


def _probe(event: str = "range_break", condition: str = "activity") -> d.Probe:
    evidence = d.Evidence(24, 27, 4, MARKETS, 6, 8, 12.0, 40.0, 26.0)
    return d.Probe(event, condition, evidence, evidence)


def _fresh_summary(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": live_attribution.SUMMARY_SCHEMA_VERSION,
        "window_days": 90,
        "generated_at": (NOW - timedelta(hours=2)).isoformat(),
        "since": (NOW - timedelta(days=90)).isoformat(),
        "overall": {"count": 20},
        "paper_matched": {"count": 10},
        "by_close_reason": {
            "take_profit": {"count": 10, "median_exit_lag_bps": 14.2, "mean_exit_lag_bps": 16.0},
            "stop_loss": {"count": 6, "median_exit_lag_bps": 22.5, "mean_exit_lag_bps": 24.0},
            "signal": {"count": 4, "median_exit_lag_bps": 1.2},
        },
        "by_regime": {},
        "by_family": {
            "rsi_momentum": {"count": 15, "decay_count": 12, "strategy_count": 2, "win_rate": 0.42, "decay_bps": -55.0},
            "funding": {"count": 8, "decay_count": 8, "strategy_count": 1, "win_rate": 0.62, "decay_bps": 18.5},
            "ema_cross": {"count": 10, "decay_count": 3, "strategy_count": 1, "win_rate": 0.33, "decay_bps": -120.0},
        },
        "overlap_pairs": [
            {"strategy_a": "S100", "strategy_b": "S200", "co_entries": 5, "jaccard_overlap": 0.71},
        ],
        "by_strategy": {
            "S100": {"family": "rsi_momentum", "stage": "live_graduated", "count": 6},
            "S200": {"family": "rsi_momentum", "stage": "probation", "count": 6},
        },
    }
    base.update(overrides)
    return base


def _make_minimal_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        """CREATE TABLE backtest_results (
            result_id TEXT PRIMARY KEY,
            strategy_id TEXT NOT NULL,
            result_type TEXT NOT NULL,
            symbol TEXT NOT NULL DEFAULT 'BTC/USDT',
            timeframe TEXT NOT NULL DEFAULT '4h',
            start_date TEXT,
            end_date TEXT,
            metrics_json TEXT NOT NULL DEFAULT '{}',
            config_json TEXT NOT NULL DEFAULT '{}'
        )"""
    )
    return conn


def test_summary_kv_key_matches_live_attribution() -> None:
    assert LIVE_ATTRIBUTION_SUMMARY_KEY == live_attribution.SUMMARY_KV_KEY


def test_attribution_schedule_preserves_operator_settings_on_upgrade(forven_db: object) -> None:
    scheduler.seed_forven_jobs()
    job_id = "forven-live-attribution"
    with get_db() as conn:
        row = conn.execute("SELECT * FROM scheduler_jobs WHERE id=?", (job_id,)).fetchone()
        assert row["enabled"] == 1 and row["schedule_type"] == "interval"
        assert int(row["schedule_expr"]) == 24 * 60 * 60 * 1000
        assert datetime.fromisoformat(row["next_run_at"]) <= datetime.now(timezone.utc) + timedelta(minutes=5)
        conn.execute("DELETE FROM scheduler_jobs WHERE id=?", (job_id,))
        conn.execute("UPDATE scheduler_jobs SET enabled=0 WHERE id='forven-weekly-review'")

    # Simulate an upgrade from the previous release. A full reseed would
    # re-enable the weekly review and overwrite customized job schedules.
    assert scheduler.reconcile_forven_jobs() == {"removed": 0, "added": 0}
    with get_db() as conn:
        assert conn.execute("SELECT enabled FROM scheduler_jobs WHERE id='forven-weekly-review'").fetchone()[0] == 0
        conn.execute("UPDATE scheduler_jobs SET enabled=0, schedule_expr='43200000' WHERE id=?", (job_id,))
    scheduler.reconcile_forven_jobs()
    scheduler.seed_forven_jobs()
    with get_db() as conn:
        row = conn.execute("SELECT enabled, schedule_expr FROM scheduler_jobs WHERE id=?", (job_id,)).fetchone()
        assert tuple(row) == (0, "43200000")


def test_scheduled_summary_reaches_research_and_survives_failed_refresh(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.runtime_stack import configure_scheduler
    from tests.test_live_attribution import _insert_backtest, _insert_strategy, _insert_trade

    scheduler.seed_forven_jobs()
    with get_db() as conn:
        job = dict(conn.execute("SELECT * FROM scheduler_jobs WHERE id='forven-live-attribution'").fetchone())
        _insert_strategy(conn, "S1", stype="rsi_momentum")
        _insert_backtest(conn, "bt-s1", "S1", {"avg_trade_pct": 0.02})
        for idx in range(5):
            _insert_trade(conn, str(idx), "S1", exit_lag_bps=None)
        _insert_trade(conn, "excluded", "S1", extra_signal_data={"funding_complete": False})
    assert scheduler._should_run_scheduler_job_in_background(job)
    refresh = live_attribution.refresh_daily_summary
    main_thread = threading.get_ident()

    def refresh_at_fixed_time() -> dict[str, Any]:
        assert threading.get_ident() != main_thread
        return refresh(now=NOW)

    monkeypatch.setattr(scheduler, "_refresh_live_attribution", None)
    monkeypatch.setattr(scheduler, "_after_backup", None)
    assert asyncio.run(scheduler.run_job(job))[0] == "error"
    monkeypatch.setattr(live_attribution, "refresh_daily_summary", refresh_at_fixed_time)
    configure_scheduler()
    assert asyncio.run(scheduler.run_job(job)) == ("ok", "5 reconciled live closes, 1 excluded")
    summary = kv_get(LIVE_ATTRIBUTION_SUMMARY_KEY)
    with get_db() as conn:
        feedback = load_discovery_feedback(conn, now=NOW)
    assert feedback["has_signal"]
    family = summary["by_strategy"]["S1"]["family"]
    assert feedback["family_decay"][family]["live_count"] == 5
    assert feedback["family_decay"][family]["decay_bps"] == -100

    def fail_refresh() -> None:
        raise sqlite3.OperationalError("temporary read failure")

    scheduler.on_live_attribution(fail_refresh)
    assert asyncio.run(scheduler.run_job(job)) == ("error", "temporary read failure")
    assert kv_get(LIVE_ATTRIBUTION_SUMMARY_KEY) == summary


def test_manual_attribution_job_registers_handler_and_reports_success(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from click.testing import CliRunner

    from forven.cli import cli

    scheduler.seed_forven_jobs()
    monkeypatch.setattr(scheduler, "_refresh_live_attribution", None)
    result = CliRunner().invoke(cli, ["scheduler", "run", "forven-live-attribution"])
    assert result.exit_code == 0, result.output
    assert "Job completed: 0 reconciled live closes, 0 excluded" in result.output
    assert kv_get(LIVE_ATTRIBUTION_SUMMARY_KEY)["schema_version"] == live_attribution.SUMMARY_SCHEMA_VERSION


def test_feedback_rejects_unversioned_future_and_invalid_comparisons() -> None:
    conn = _make_minimal_db()
    baseline = load_discovery_feedback(conn, now=NOW)
    legacy = _fresh_summary()
    legacy.pop("schema_version")
    for summary in (
        legacy,
        _fresh_summary(schema_version=1),
        _fresh_summary(generated_at=(NOW + timedelta(minutes=1)).isoformat()),
        _fresh_summary(generated_at="invalid"),
    ):
        conn.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (LIVE_ATTRIBUTION_SUMMARY_KEY, json.dumps(summary)))
        assert load_discovery_feedback(conn, now=NOW) == baseline
    for count in (None, True, "5", float("inf"), 5.5, -1, 0, 4, 11):
        summary = _fresh_summary(
            by_family={"rsi": {"count": 10, "decay_count": count, "decay_bps": -150.0}},
            by_close_reason={},
            overlap_pairs=[],
        )
        conn.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (LIVE_ATTRIBUTION_SUMMARY_KEY, json.dumps(summary)))
        feedback = load_discovery_feedback(conn, now=NOW)
        assert not feedback["has_signal"]
        assert creation.format_discovery_feedback(feedback) == ""


def test_missing_empty_invalid_and_stale_summary_preserves_baseline() -> None:
    bare = sqlite3.connect(":memory:")
    assert load_discovery_feedback(bare, now=NOW)["has_signal"] is False

    conn = _make_minimal_db()
    assert load_discovery_feedback(conn, now=NOW)["has_signal"] is False

    for bad_value in ("{not-json", "null", "[]", '"str"', json.dumps({"by_family": {}})):
        conn.execute(
            "INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)",
            (LIVE_ATTRIBUTION_SUMMARY_KEY, bad_value),
        )
        fb = load_discovery_feedback(conn, now=NOW)
        assert fb["has_signal"] is False
        assert fb["family_decay"] == {}
        assert fb["overlap_pairs"] == []

    stale = _fresh_summary(generated_at=(NOW - timedelta(days=30)).isoformat())
    conn.execute(
        "INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)",
        (LIVE_ATTRIBUTION_SUMMARY_KEY, json.dumps(stale)),
    )
    stale_fb = load_discovery_feedback(conn, now=NOW, max_age_days=14)
    assert stale_fb["has_signal"] is False
    assert stale_fb["family_decay"] == {}

    slots = list(enumerate(MARKETS))
    baseline = assign_questions(slots, probes=[_probe()], end=END.isoformat(), **COSTS, recent=(), outcomes={})
    with_empty = assign_questions(
        slots, probes=[_probe()], end=END.isoformat(), **COSTS, recent=(), outcomes={},
        feedback=empty_discovery_feedback(),
    )
    with_stale = assign_questions(
        slots, probes=[_probe()], end=END.isoformat(), **COSTS, recent=(), outcomes={},
        feedback=stale_fb,
    )
    assert with_empty == baseline
    assert with_stale == baseline
    assert creation.format_discovery_feedback(None) == ""
    assert creation.format_discovery_feedback({}) == ""
    assert creation.format_discovery_feedback(stale_fb) == ""


def test_exhausted_families_and_zero_holdout_leakage() -> None:
    conn = _make_minimal_db()
    cfg = normalize_settings({"enabled": True, "roll": "quarterly", "lag_quarters": 1, "max_family_shots": 5})
    cutoff = current_cutoff(cfg, now=NOW)
    assert cutoff is not None
    prev_cutoff = cutoff - pd.DateOffset(months=3)
    cutoff_iso = cutoff.isoformat()
    cutoff_date = cutoff.strftime("%Y-%m-%d")

    canary_metrics = json.dumps({
        "verdict": "SECRET_VERDICT_FAIL",
        "cutoff": cutoff_iso,
        "out_of_sample": {"sharpe_ratio": 9.87654, "total_return_pct": -0.43219, "pnl_usd": -87654.32},
    })

    rows = [
        # 5 spent shots for rsi at current cutoff -> exhausted (5/5 default)
        ("r1", "S1", "holdout", "2026-07-01", "2026-10-15", {"status": "succeeded", "request": {"family": "rsi", "cutoff": cutoff_iso}}),
        ("r2", "S2", "holdout", "2026-07-01", "2026-10-15", {"status": "running", "request": {"family": "rsi", "cutoff": cutoff_iso}}),
        ("r3", "S3", "holdout", "2026-07-01", "2026-10-15", {"status": "cancelled", "holdout_spent": True, "request": {"family": "rsi", "cutoff": cutoff_iso}}),
        ("r4", "S9", "holdout", "2026-07-01", "2026-10-15", {"status": "succeeded", "request": {"family": "rsi", "cutoff": cutoff_iso}}),
        ("r5", "S10", "holdout", "2026-07-01", "2026-10-15", {"status": "succeeded", "request": {"family": "rsi", "cutoff": cutoff_iso}}),
        # 2 spent + 1 failed unspent + 1 previous-quarter spent for ema -> NOT exhausted (2/3)
        ("e1", "S4", "holdout", "2026-07-01", "2026-10-15", {"status": "succeeded", "request": {"family": "ema", "cutoff": cutoff_iso}}),
        ("e2", "S5", "holdout", "2026-07-01", "2026-10-15", {"status": "succeeded", "request": {"family": "ema", "cutoff": cutoff_iso}}),
        ("e3", "S6", "holdout", "2026-07-01", "2026-10-15", {"status": "failed", "holdout_spent": False, "request": {"family": "ema", "cutoff": cutoff_iso}}),
        ("e4", "S7", "holdout", "2026-04-01", "2026-07-01", {"status": "succeeded", "request": {"family": "ema", "cutoff": prev_cutoff.isoformat()}}),
        # Non-holdout row must be ignored
        ("b1", "S8", "backtest", "2026-01-01", "2026-06-01", {"status": "succeeded", "request": {"family": "ema", "cutoff": cutoff_iso}}),
    ]
    for rid, sid, rtype, sd, ed, config in rows:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id, strategy_id, result_type, start_date, end_date, metrics_json, config_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (rid, sid, rtype, sd, ed, canary_metrics, json.dumps(config)),
        )

    executed_sql: list[str] = []
    conn.set_trace_callback(executed_sql.append)
    fb = load_discovery_feedback(conn, now=NOW)
    conn.set_trace_callback(None)

    assert fb["has_signal"] is True
    assert fb["exhausted_families"] == ["rsi"]
    assert fb["family_budget_counts"] == {"ema": 2, "rsi": 5}
    assert fb["max_family_shots"] == 5

    # Verify SQL never references forbidden sealed holdout columns
    holdout_queries = [q.lower() for q in executed_sql if "backtest_results" in q.lower()]
    assert holdout_queries
    for query in holdout_queries:
        assert "metrics_json" not in query
        assert "start_date" not in query
        assert "end_date" not in query
        assert "select *" not in query

    # Verify neither returned payload nor formatted prompt leaks sealed holdout values or dates
    prompt = creation.format_discovery_feedback(fb)
    assert "rsi (5/5)" in prompt
    assert "ema" not in prompt
    serialized = json.dumps(fb) + "\n" + prompt
    for forbidden in ("SECRET_VERDICT_FAIL", "9.87654", "0.43219", "87654", cutoff_date, "2026-10-15"):
        assert forbidden not in serialized

    # Respects forven:settings override (max_family_shots=2 exhausts ema too)
    conn.execute(
        "INSERT INTO kv (key, value) VALUES (?, ?)",
        ("forven:settings", json.dumps({"research_settings": {"research_holdout": {"max_family_shots": 2}}})),
    )
    fb_tight = load_discovery_feedback(conn, now=NOW)
    assert fb_tight["exhausted_families"] == ["ema", "rsi"]

    # Holdout disabled -> no exhausted families
    fb_off = load_discovery_feedback(conn, now=NOW, holdout_settings={"enabled": False})
    assert fb_off["exhausted_families"] == []
    assert fb_off["has_signal"] is False


def test_negative_decay_and_exhaustion_deprioritize_while_respecting_min_count() -> None:
    slots = list(enumerate([None, None, None]))
    baseline = assign_questions(slots, probes=[], end="", **COSTS, recent=(), outcomes={})

    # live_count < MIN_LIVE_DECAY_COUNT must NOT trigger a penalty
    low_sample_fb = {
        "family_decay": {"rsi_momentum": {"live_count": MIN_LIVE_DECAY_COUNT - 1, "decay_bps": -500.0}},
    }
    assert assign_questions(
        slots, probes=[], end="", **COSTS, recent=(), outcomes={}, feedback=low_sample_fb,
    ) == baseline

    # First question in QUESTIONS is liquidity_recovery (maps to bollinger, vwap, rsi).
    # Penalizing rsi_momentum with >= 5 closes pushes liquidity_recovery behind unpenalized questions on biased slots.
    decay_fb = {
        "family_decay": {"rsi_momentum": {"live_count": 10, "decay_bps": -60.0}},
    }
    first_slot = assign_questions([(0, None)], probes=[], end="", **COSTS, recent=(), outcomes={}, feedback=decay_fb)
    assert baseline[0].record["mechanism_id"] == "liquidity_recovery"
    assert first_slot[0].record["mechanism_id"] != "liquidity_recovery"

    # Exhausting funding pushes crowded_carry behind unpenalized questions even when crowded_carry has fewer visits
    recent = tuple(
        ("", q, "")
        for q in QUESTIONS
        if q != "crowded_carry"
        for _ in range(2)
    )
    no_fb = assign_questions([(0, None)], probes=[], end="", **COSTS, recent=recent, outcomes={})
    assert no_fb[0].record["mechanism_id"] == "crowded_carry"
    exhausted_fb = {"exhausted_families": ["funding"]}
    with_exhausted = assign_questions(
        [(0, None)], probes=[], end="", **COSTS, recent=recent, outcomes={}, feedback=exhausted_fb,
    )
    assert with_exhausted[0].record["mechanism_id"] != "crowded_carry"

    # Bounded penalty: if every other question was visited 10 times, crowded_carry is NOT permanently banned
    heavy_recent = tuple(
        ("", q, "")
        for q in QUESTIONS
        if q != "crowded_carry"
        for _ in range(10)
    )
    not_banned = assign_questions(
        [(0, None)], probes=[], end="", **COSTS, recent=heavy_recent, outcomes={}, feedback=exhausted_fb,
    )
    assert not_banned[0].record["mechanism_id"] == "crowded_carry"

    # Repeated overlap_pairs involving funding also deprioritize crowded_carry
    overlap_fb = {
        "overlap_pairs": [
            {"strategy_a": "S1", "strategy_b": "S2", "co_entries": 4, "jaccard_overlap": 0.6, "family_a": "funding", "family_b": "funding"},
            {"strategy_a": "S3", "strategy_b": "S4", "co_entries": 3, "jaccard_overlap": 0.5, "family_a": "funding", "family_b": "funding"},
        ],
    }
    one_visit_recent = tuple(("", q, "") for q in QUESTIONS if q != "crowded_carry")
    with_overlap = assign_questions(
        [(0, None)], probes=[], end="", **COSTS, recent=one_visit_recent, outcomes={}, feedback=overlap_fb,
    )
    assert with_overlap[0].record["mechanism_id"] != "crowded_carry"


@pytest.mark.parametrize("count", [2, 3, 4, 5, 7, 10])
def test_exploration_floor_preserves_at_least_30_percent_unbiased_slots(count: int) -> None:
    expected_floor = max(1, math.ceil(count * EXPLORATION_FLOOR_SHARE))
    # Give every question except crowded_carry 2 prior visits; penalize crowded_carry strongly (-100 bps, +3 penalty).
    recent = tuple(
        ("", q, "")
        for q in QUESTIONS
        if q != "crowded_carry"
        for _ in range(2)
    )
    fb = {
        "family_decay": {"funding": {"live_count": 15, "decay_bps": -100.0}},
    }
    slots = [(i, None) for i in range(count)]
    allocated = assign_questions(slots, probes=[], end="", **COSTS, recent=recent, outcomes={}, feedback=fb)

    floor_slots = [i for i in range(count) if allocated[i].record.get("exploration_floor") is True]
    assert len(floor_slots) == expected_floor
    assert len(floor_slots) / count >= 0.30

    # Biased prefix avoids crowded_carry (0 + 3 > 2 + 0); first unbiased floor slot rescues it (0 < 2)
    biased_count = count - expected_floor
    for i in range(biased_count):
        assert allocated[i].record["mechanism_id"] != "crowded_carry"
    assert allocated[biased_count].record["mechanism_id"] == "crowded_carry"


def test_run_creation_cycle_attaches_feedback_only_to_explore_and_keeps_plan_hash(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.system_pause import set_system_mode

    set_system_mode("auto")
    now_dt = datetime.now(timezone.utc)
    cfg = normalize_settings({"enabled": True, "roll": "quarterly", "lag_quarters": 1, "max_family_shots": 1})
    cutoff = current_cutoff(cfg, now=now_dt)
    assert cutoff is not None

    kv_set(LIVE_ATTRIBUTION_SUMMARY_KEY, {
        **_fresh_summary(generated_at=now_dt.isoformat()),
    })
    kv_set("forven:settings", {"research_settings": {"research_holdout": {"max_family_shots": 1}}})
    with get_db() as conn:
        conn.execute(
            """INSERT INTO strategies (id, name, type, symbol, timeframe, params, stage)
               VALUES ('S_HO', 'RSI Test', 'rsi_momentum', 'BTC/USDT', '4h', '{}', 'paper')"""
        )
        conn.execute(
            """INSERT INTO backtest_results
               (result_id, strategy_id, result_type, start_date, end_date, metrics_json, config_json)
               VALUES (?, 'S_HO', 'holdout', '2026-07-01', '2026-10-15', ?, ?)""",
            (
                "ho_1",
                json.dumps({"verdict": "CANARY_PASS", "out_of_sample": {"sharpe_ratio": 7.7777}}),
                json.dumps({"status": "succeeded", "request": {"family": "rsi", "cutoff": cutoff.isoformat()}}),
            ),
        )

    monkeypatch.setattr(creation, "creation_settings", lambda: {
        "outside_idea_share_pct": 34, "daily_budget": 4, "max_in_flight": 3,
    })
    monkeypatch.setattr(creation, "outside_idea_source_types", lambda: ["blog"])
    monkeypatch.setattr(creation_markets, "liquid_universe", lambda: list(MARKETS))
    monkeypatch.setattr(creation, "_research_panel", lambda *args: ([_probe()], END.isoformat(), 4.5, 2.0))

    result = creation.run_creation_cycle()
    assert result["status"] == "queued"

    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, input_data, description FROM agent_tasks WHERE type = ? ORDER BY id",
            (creation.CREATION_TASK_TYPE,),
        ).fetchall()
    assert len(rows) == 3

    explore_row = next(r for r in rows if (json.loads(r["input_data"]).get("discovery") or {}).get("kind") == "explore")
    challenge_row = next(r for r in rows if (json.loads(r["input_data"]).get("discovery") or {}).get("kind") == "challenge")
    outside_row = next(r for r in rows if json.loads(r["input_data"]).get("outside_idea"))

    assert "Recent live performance & budget context" in explore_row["description"]
    assert "rsi (1/1)" in explore_row["description"]
    assert "rsi_momentum (-55.0 bps, 12 closes)" in explore_row["description"]
    assert "funding (+18.5 bps, 8 closes)" in explore_row["description"]
    assert "ema_cross" not in explore_row["description"]  # only 3 closes (< 5)
    assert "take_profit (10 closes, median exit lag 14.2 bps)" in explore_row["description"]
    assert "S100 / S200 (5 co-entries, Jaccard 0.71)" in explore_row["description"]
    assert "CANARY_PASS" not in explore_row["description"]
    assert "7.7777" not in explore_row["description"]
    assert cutoff.strftime("%Y-%m-%d") not in explore_row["description"]

    assert "Recent live performance & budget context" not in challenge_row["description"]
    assert "Recent live performance & budget context" not in outside_row["description"]

    # forven:creation_plan:<task_id> hash binding remains intact
    with get_db() as conn:
        conn.execute("UPDATE agent_tasks SET status = 'running' WHERE id = ?", (explore_row["id"],))
    target = json.loads(explore_row["input_data"])["target_symbol"]
    idea = creation.declare_discovery_idea(str(explore_row["id"]), {
        "title": "Test hypothesis",
        "market_thesis": "Temporary dislocation resets.",
        "mechanism": "Liquidity providers rebalance.",
        "disproof": "Negative net return on comparison market.",
        "target_assets": [target],
        "target_timeframes": ["4h"],
        "source_type": "autonomous",
        "origin_agent_id": creation.CREATION_AGENT_ID,
    })
    assert idea is not None
    plan = creation.discovery_plan(str(explore_row["id"]))
    assert plan is not None
    assert plan.hypothesis_id == idea["id"]
    with get_db() as conn:
        frozen_raw = conn.execute(
            "SELECT value FROM kv WHERE key = ?",
            (f"forven:creation_plan:{explore_row['id']}",),
        ).fetchone()
    assert frozen_raw is not None
    frozen = json.loads(frozen_raw[0])
    assert frozen["declaration_hash"]
    assert frozen["hypothesis_id"] == idea["id"]
