"""Operator rollback of one migrated research stage is never deployment approval."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3

from click.testing import CliRunner
import pytest

from forven import db
from forven.cli import cli


def _row(stage: str = "gauntlet", sid: str = "S00001") -> None:
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO strategies (id,name,type,runtime_type,symbol,timeframe,params,stage,status,owner,
                                       created_at,updated_at,stage_changed_at,notes)
               VALUES (?,?,'rsi_momentum','rsi_momentum','BTC/USDT','1h','{}',?,?,'simulation-agent',
                       '2026-05-01','2026-05-02','2026-05-02','operator notes')""",
            (sid, sid, stage, stage),
        )


def _snapshot(stage: str = "gauntlet", current: str = "quick_screen") -> str:
    _row(stage)
    with db.get_db() as conn:
        key = db.save_migration_snapshot(conn, "S00001", "gauntlet_backtest_demotion")
        conn.execute("UPDATE strategies SET stage=?,status=? WHERE id='S00001'", (current, current))
    return key


def _state() -> dict:
    with db.get_db() as conn:
        return {
            table: [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
            for table in ("strategies", "migration_snapshots", "strategy_events", "trades", "approvals")
        }


@pytest.mark.parametrize("target", ["paper", "live_graduated", "deployed", "probation", "review", "ceo_review", "bogus"])
def test_strategy_restore_cannot_admit_a_live_paper_or_retired_target(forven_db: Path, target: str) -> None:
    key = _snapshot(target)
    before = _state()
    with pytest.raises(ValueError, match="(?i)(research|pipeline)"):
        db.restore_migration_snapshot(key)
    assert _state() == before


@pytest.mark.parametrize("current", ["paper", "live_graduated", "archived", "rejected", "probation"])
def test_stale_snapshot_cannot_orphan_active_positions_or_reset_a_terminal_state(
    forven_db: Path, current: str,
) -> None:
    key = _snapshot(current=current)
    before = _state()
    with pytest.raises(ValueError, match="(?i)(research|pipeline)"):
        db.restore_migration_snapshot(key)
    assert _state() == before


@pytest.mark.parametrize("corruption", ["foreign_id", "missing", "reused", "changed", "mixed", "bad_json", "array"])
def test_unrelated_or_corrupt_snapshots_leave_no_false_restoration_events(
    forven_db: Path, corruption: str,
) -> None:
    key = _snapshot()
    _row("quick_screen", "S00002")
    with db.get_db() as conn:
        if corruption == "foreign_id":
            conn.execute("UPDATE migration_snapshots SET snapshot_json=json_set(snapshot_json,'$.id','S00002')")
        elif corruption == "missing":
            conn.execute("DELETE FROM strategies WHERE id='S00001'")
        elif corruption == "reused":
            conn.execute("UPDATE strategies SET created_at='2026-09-01' WHERE id='S00001'")
        elif corruption == "changed":
            conn.execute("UPDATE strategies SET params='{\"period\":42}' WHERE id='S00001'")
        elif corruption == "mixed":
            conn.execute("UPDATE migration_snapshots SET snapshot_json=json_set(snapshot_json,'$.status','live_graduated')")
        else:
            conn.execute("UPDATE migration_snapshots SET snapshot_json=?", ("[" if corruption == "bad_json" else "[]",))
    before = _state()
    with pytest.raises(ValueError, match="(?i)(snapshot|strategy)"):
        db.restore_migration_snapshot(key)
    assert _state() == before


def test_unstamped_active_position_blocks_strategy_only_rollbacks(forven_db: Path) -> None:
    key = _snapshot()
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO trades(id,strategy,strategy_id,asset,direction,size,entry_price,status,execution_type)
               VALUES ('E00001','S00001','','BTC','long',1,100,'OPEN','live')"""
        )
    before = _state()
    with pytest.raises(ValueError, match="(?i)(open|position)"):
        db.restore_migration_snapshot(key)
    assert _state() == before


def test_single_strategy_rollback_is_reversible_and_audited(forven_db: Path) -> None:
    key = _snapshot()
    result = db.restore_migration_snapshot(key)
    assert result["restored_stage"] == "gauntlet"
    after = _state()
    [initial, recovery] = after["migration_snapshots"]
    assert initial["snapshot_id"] == key and recovery["snapshot_id"] == result["recovery_snapshot_id"]
    assert json.loads(recovery["snapshot_json"])["stage"] == "quick_screen"
    [event] = after["strategy_events"]
    assert (event["from_state"], event["to_state"]) == ("quick_screen", "gauntlet")
    assert key in event["reason"]
    assert db.restore_migration_snapshot(result["recovery_snapshot_id"])["restored_stage"] == "quick_screen"
    restored = _state()["strategies"][0]
    assert restored["stage"] == restored["status"] == "quick_screen"
    assert restored["notes"] == "operator notes"


def test_restore_and_recovery_snapshot_rollback_together_if_audit_fails(forven_db: Path) -> None:
    key = _snapshot()
    with db.get_db() as conn:
        conn.execute("CREATE TRIGGER reject_audit BEFORE INSERT ON strategy_events "
                     "BEGIN SELECT RAISE(ABORT, 'audit failed'); END")
    before = _state()
    with pytest.raises(sqlite3.IntegrityError, match="audit failed"):
        db.restore_migration_snapshot(key)
    assert _state() == before


def test_cli_restores_the_real_gauntlet_demotion_and_displays_its_undo_key(forven_db: Path) -> None:
    from forven.brain import run_gauntlet_backtest_migration

    _row()
    run_gauntlet_backtest_migration()
    [snapshot] = _state()["migration_snapshots"]
    assert _state()["strategies"][0]["stage"] == "quick_screen"
    restored = CliRunner().invoke(cli, ["db", "restore-snapshot", snapshot["snapshot_id"]])
    assert restored.exit_code == 0, restored.output
    state = _state()
    assert state["strategies"][0]["stage"] == "gauntlet"
    assert len(state["migration_snapshots"]) == 2
    assert state["migration_snapshots"][-1]["snapshot_id"] in restored.output


@pytest.mark.parametrize("kind", ["reserved", "active", "paused", "demoting", "graduated"])
def test_snapshot_cannot_resume_research_over_unreconciled_live_state(forven_db: Path, kind: str) -> None:
    key = _snapshot()
    with db.get_db() as conn:
        if kind == "reserved":
            conn.execute(
                "INSERT INTO portfolio_positions(trade_id,asset,direction,strategy,strategy_id,risk_pct) "
                "VALUES ('E999','BTC','long','legacy','S00001',0.01)"
            )
        else:
            conn.execute("INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES ('S00001',?,.1)", (kind,))
    before = _state()
    with pytest.raises(ValueError, match="(?i)(open|position)"):
        db.restore_migration_snapshot(key)
    assert _state() == before


def test_cli_snapshot_failure_cannot_echo_malformed_content_or_create_an_undo_row(forven_db: Path) -> None:
    key = _snapshot()
    with db.get_db() as conn:
        conn.execute("UPDATE migration_snapshots SET snapshot_json=?", ("fake-secret-for-restore",))
    result = CliRunner().invoke(cli, ["db", "restore-snapshot", key])
    assert result.exit_code == 1
    assert "snapshot" in result.output and "profile" in result.output
    assert "fake-secret-for-restore" not in result.output
    assert len(_state()["migration_snapshots"]) == 1


@pytest.mark.parametrize("runtime,market,params", [
    (None, "BTC", {}),
    (" ", "BTC/USDT", {}),
    ("rsi_momentum", "GENERIC", {"_asset": "ETH"}),
    (None, "", {"pair": "SOL/USDT"}),
])
def test_original_migration_identity_survives_supported_startup_repairs(
    forven_db: Path, runtime: str | None, market: str, params: dict,
) -> None:
    _row()
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET runtime_type=?,symbol=?,params=? WHERE id='S00001'",
                     (runtime, market, json.dumps(params)))
        key = db.save_migration_snapshot(conn, "S00001", "gauntlet_backtest_demotion")
        conn.execute("UPDATE strategies SET stage='quick_screen',status='quick_screen'")
    db.init_db()
    startup = _state()["strategies"][0]
    assert startup["runtime_type"] == "rsi_momentum"
    assert startup["symbol"] == (market if market.startswith("BTC") else
                                 db.normalize_strategy_symbol_strict(market, params))
    assert db.restore_migration_snapshot(key)["restored_stage"] == "gauntlet"
    restored = _state()["strategies"][0]
    assert restored["runtime_type"] == startup["runtime_type"] and restored["symbol"] == startup["symbol"]


@pytest.mark.parametrize("field,changed", [("symbol", "ETH/USDT"), ("runtime_type", "bollinger")])
def test_different_markets_and_strategies_still_require_current_evidence(
    forven_db: Path, field: str, changed: str,
) -> None:
    key = _snapshot()
    with db.get_db() as conn:
        conn.execute(f"UPDATE strategies SET {field}=? WHERE id='S00001'", (changed,))
    with pytest.raises(ValueError, match="Snapshot no longer matches"):
        db.restore_migration_snapshot(key)
    assert _state()["strategies"][0]["stage"] == "quick_screen"


def test_unknown_market_cannot_use_a_startup_fallback_as_identity(forven_db: Path) -> None:
    _row()
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET symbol='GENERIC',params='{}'")
        key = db.save_migration_snapshot(conn, "S00001", "gauntlet_backtest_demotion")
        conn.execute("UPDATE strategies SET stage='quick_screen',status='quick_screen'")
    db.init_db()
    assert _state()["strategies"][0]["symbol"] == "BTC/USDT"
    with pytest.raises(ValueError, match="Snapshot no longer matches"):
        db.restore_migration_snapshot(key)
