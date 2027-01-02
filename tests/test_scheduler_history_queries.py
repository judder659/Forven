"""Regression coverage for scheduled jobs over large historical ledgers."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from forven import db
from forven.data_manager import DataManager
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet import engine
from tests.test_engine_provenance import _insert_result, _strategy


@pytest.fixture
def statements(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    original = db.get_db
    traced: list[str] = []

    @contextmanager
    def capture() -> Iterator[sqlite3.Connection]:
        with original() as conn:
            conn.set_trace_callback(traced.append)
            yield conn

    monkeypatch.setattr(db, "get_db", capture)
    return traced


def _plan(statements: list[str], fragment: str) -> str:
    sql = next(s for s in statements if fragment in s)
    with db.get_db() as conn:
        return "\n".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql))


def test_basis_discovery_only_visits_recent_reports(
    statements: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = DataManager()
    monkeypatch.setattr("forven.data.DATA_DIR", tmp_path)
    monkeypatch.setattr("forven.data_manager.BASIS_DIR", tmp_path / "basis")
    monkeypatch.setattr(manager, "_delisted_symbols", lambda: set())
    sid = _strategy(stage="archived")
    now = datetime.now(timezone.utc)
    for symbol, age, deleted in [("BTC", 1, None), ("ETH", 8, None), ("DOGE", 1, now.isoformat())]:
        (tmp_path / (symbol + "-USDT")).mkdir()
        _insert_result(sid, "backtest", result_id=symbol, created_at=(now - timedelta(days=age)).isoformat())
        with db.get_db() as conn:
            conn.execute("UPDATE backtest_results SET symbol=?, deleted_at=? WHERE result_id=?", (symbol, deleted, symbol))
    monkeypatch.setattr(manager._basis, "collect", lambda symbol: 1)
    assert manager.collect_basis()["symbols"] == {"BTC-USDT": 1}
    plan = _plan(statements, "SELECT DISTINCT symbol FROM backtest_results")
    assert "idx_backtest_results_created_at" in plan, plan


def test_concurrent_collector_cannot_read_another_cycles_timeframes(monkeypatch: pytest.MonkeyPatch) -> None:
    manager = DataManager()
    values = iter([{"1h"}, {"4h"}])
    monkeypatch.setattr(manager, "_fetch_active_timeframes", lambda symbol: next(values))
    with manager._cycle_cache(), ThreadPoolExecutor(max_workers=1) as pool:
        assert manager.get_active_timeframes("BTC") == {"1h"}
        assert pool.submit(manager.get_active_timeframes, "BTC").result() == {"4h"}
        assert manager.get_active_timeframes("BTC") == {"1h"}


def test_current_archives_do_not_hide_later_stale_evidence_or_delay_active_work(
    statements: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.gauntlet.settings import build_settings_snapshot
    from forven.gauntlet.store import create_or_get_workflow

    monkeypatch.setattr(engine, "_ARCHIVE_SWEEP_PAGE", 2)
    archived = sorted(_strategy(stage="archived", name=f"Archived {n}") for n in range(3))
    active = _strategy()
    create_or_get_workflow(strategy_id=active, created_by="pytest", settings_snapshot=build_settings_snapshot())
    for sid in [*archived, active]:
        stale = sid in (archived[-1], active)
        _insert_result(sid, "walk_forward", result_id=sid, engine_version=BACKTEST_ENGINE_VERSION - int(stale))
    marker = engine._engine_rebaseline_marker_key(archived[-1])
    assert engine.requeue_stale_engine_artifacts()["reset"] == 1
    assert db.kv_get(marker) is None
    plan = _plan(statements, "SELECT 1 FROM backtest_results br WHERE br.strategy_id=s.id")
    assert "SEARCH br USING INDEX idx_backtest_results_strategy_id" in plan, plan
    assert "SCAN br" not in plan
    engine.requeue_stale_engine_artifacts()
    assert db.kv_get(marker)["action"] == "skipped_not_gauntlet_archive"
    # An earlier page can gain evidence after the cursor passes it.
    _insert_result(archived[0], "walk_forward", result_id="late", engine_version=BACKTEST_ENGINE_VERSION - 1)
    engine.requeue_stale_engine_artifacts()
    assert db.kv_get(engine._engine_rebaseline_marker_key(archived[0]))["action"] == "skipped_not_gauntlet_archive"


def test_oi_discovery_batches_markets_without_mixing_quotes(
    statements: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = DataManager()
    monkeypatch.setattr("forven.data_manager.OI_DIR", tmp_path)
    monkeypatch.setattr(manager, "get_active_symbols", lambda: {"BTC-USDT", "BTC-USDC", "ETH-USDT"})
    monkeypatch.setattr(manager, "_research_oi_targets", lambda: {"BTC-USDC": {"6h"}})
    monkeypatch.setattr(manager._oi, "collect", lambda symbol, frame: 1)
    (tmp_path / "ETH-USDT").mkdir()
    (tmp_path / "ETH-USDT" / "4h.parquet").touch()
    with db.get_db() as conn:
        conn.executemany(
            """INSERT INTO strategies(id, name, type, symbol, timeframe, stage)
               VALUES (?, 'market', 'rsi_momentum', ?, ?, ?)""",
            [("a", "BTC", "15m", "paper"), ("b", "BTC/USDT", "2h", "live_graduated"),
             ("c", "BTC-USDC", "30m", "gauntlet"), ("d", "ETH", "5m", "archived")],
        )
    assert manager.collect_oi() == {
        "BTC-USDT": {"15m": 1, "2h": 1},
        "BTC-USDC": {"15m": 1, "30m": 1, "6h": 1},
        "ETH-USDT": {"1h": 1},
    }
    fragment = "SELECT DISTINCT symbol, timeframe FROM strategies"
    assert sum(fragment in sql for sql in statements) == 1
    assert "idx_strategies_stage_market" in _plan(statements, fragment)


def test_testing_candidates_preserve_aliases_and_exclude_unrelated_rows(
    statements: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import evolution

    monkeypatch.setattr(evolution, "get_db", db.get_db)
    with db.get_db() as conn:
        conn.executemany(
            """INSERT INTO strategies(id, name, type, stage, status, owner, updated_at)
               VALUES (?, 'candidate', 'rsi_momentum', ?, 'testing', ?, ?)""",
            [("a", " QUICK_SCREEN ", "brain", "2025-02-01"), ("b", "", "brain", "2025-01-01"),
             ("c", "validation", "brain", "2025-03-01"), ("d", "gauntlet", " System ", ""),
             ("e", "live_graduated", "brain", ""), ("f", "unknown", "brain", ""),
             ("g", "archived", "brain", ""), ("h", "prebuilt", "brain", "")],
        )
    assert [(s["id"], s["stage"]) for s in evolution._testing_candidates()] == [
        ("c", "gauntlet"), ("a", "quick_screen"), ("b", "gauntlet"),
    ]
    assert "idx_strategies_stage_market" in _plan(statements, "SELECT s.* FROM strategies s")


def test_weekly_optimization_only_reads_explicit_deployments(
    statements: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.strategies import optimizer

    sid = _strategy(stage="live_graduated")
    monkeypatch.setattr(optimizer, "optimize_strategy", lambda **kwargs: kwargs)
    monkeypatch.setattr(optimizer.time, "sleep", lambda _: None)
    assert optimizer.optimize_all_deployed() == []
    assert "idx_strategies_deployed" in _plan(statements, "WHERE status='deployed'")
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET status='deployed' WHERE id=?", (sid,))
    assert optimizer.optimize_all_deployed() == [
        {"strategy_id": sid, "asset": "ETH/USDT", "strategy_type": "rsi_momentum"},
    ]
