"""Only repair an injected asset proven wrong by the exact blocked workflow."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest

from forven.db import get_db
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet.engine import resume_workflow, tick_active_gauntlet_workflows
from forven.gauntlet.market_recovery import repair_market_conflicts
from forven.gauntlet.store import get_workflow_detail
from forven.gauntlet.tasks import run_paper_promotion_gate
from forven.strategies import registry
from tests.test_pipeline_outcome_integrity import _workflow
from tests.test_promotion_execution_contract import _contract


@pytest.fixture
def conflict(forven_db: Path) -> dict:
    registry.discover(include_custom=False)
    workflow = _workflow()
    params = {"_asset": "BTC", "_timeframe": "1h", "rsi_period": 14}
    cfg = {"symbol": "ETH", "params": params, "engine_version": BACKTEST_ENGINE_VERSION, "execution_contract": _contract(params=params)}
    with get_db() as conn:
        conn.execute(
            """UPDATE strategies SET params=?,stage='gauntlet',status='gauntlet',metrics='{"sharpe":3}',
                      pinned_backtest_id='screen' WHERE id=?""", (json.dumps(params), workflow["strategy_id"]),
        )
        for rid in ("screen", "confirmed"):
            conn.execute(
                """INSERT INTO backtest_results(result_id,strategy_id,symbol,timeframe,config_json,metrics_json)
                   VALUES (?,?,'ETH','1h',?,'{"total_trades":80}')""",
                (rid, workflow["strategy_id"], json.dumps(cfg)),
            )

    def runner(context: dict, step: dict) -> dict:
        if step["step_key"] == "paper_promotion_gate":
            return run_paper_promotion_gate(context, step)
        return {"status": "passed", "result_id": "confirmed" if step["step_key"] == "confirmation_backtest" else "screen"}

    resume_workflow(workflow["id"], max_steps=20, runner=runner)
    assert get_workflow_detail(workflow["id"])["workflow"]["status"] == "blocked_operator"
    return workflow


def test_tick_repairs_only_asset_and_restarts_from_screen(conflict: dict) -> None:
    visited = []

    def runner(context: dict, step: dict) -> dict:
        visited.append(step["step_key"])
        return {"status": "passed", "result_id": "fresh"}

    summary = tick_active_gauntlet_workflows(runner=runner)
    assert summary["evidence_recovery"]["market_identities_repaired"] == 1
    assert visited == ["quick_screen"]
    assert repair_market_conflicts() == 0
    with get_db() as conn:
        row = conn.execute("SELECT * FROM strategies WHERE id=?", (conflict["strategy_id"],)).fetchone()
        assert json.loads(row["params"]) == {"_asset": "ETH", "_timeframe": "1h", "rsi_period": 14}
        assert row["symbol"] == "ETH/USDT" and row["stage"] == "gauntlet" and row["pinned_backtest_id"] == "screen"
        assert "sharpe" not in json.loads(row["metrics"])
        assert conn.execute("SELECT COUNT(*) FROM backtest_results").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM gauntlet_steps WHERE result_id IN ('screen','confirmed')").fetchone()[0] == 0
        event = conn.execute("SELECT payload_json FROM gauntlet_events WHERE event_type='market_identity_repaired'").fetchone()
        assert json.loads(event[0])["previous_asset"] == "BTC"
        assert conn.execute("SELECT COUNT(*) FROM strategy_events").fetchone()[0] == 0


@pytest.mark.parametrize("upgrade", [False, True])
def test_default_scheduler_dispatches_both_repairs(
    conflict: dict, monkeypatch: pytest.MonkeyPatch, upgrade: bool,
) -> None:
    """Exercise the job shipped to new profiles and restored on an upgrade."""
    from forven import paper_revalidation as queue, scheduler
    from forven.gauntlet import engine
    from tests.test_paper_revalidation import _reply, _seed

    if upgrade:
        scheduler.add_job("existing", "Existing", "interval", "60000", "existing")
        scheduler.reconcile_forven_jobs()
    else:
        scheduler.seed_forven_jobs()
    job, = [j for j in scheduler.get_enabled_jobs() if j["id"] == "forven-gauntlet-step-loop"]
    with get_db() as conn:
        _seed(conn, "S-OLD")
        _seed(conn, "S-CURRENT", engine=BACKTEST_ENGINE_VERSION)

    # Keep scheduling, discovery, repair and publication real. Replace only
    # the numerical workloads, so the test needs no exchange or market data.
    visited = []

    def screen(context: dict, step: dict) -> dict:
        visited.append((context["strategy_id"], step["step_key"]))
        return {"status": "blocked_data", "message": "No candles in fixture"}

    monkeypatch.setattr(engine, "tick_active_gauntlet_workflows",
                        lambda **kwargs: tick_active_gauntlet_workflows(runner=screen, **kwargs))
    monkeypatch.setattr(queue, "_run_isolated", lambda inputs, *_: _reply(inputs))
    monkeypatch.setattr(queue, "_PASS_LOCK", threading.Lock())
    assert asyncio.run(scheduler.run_job(job)) == ("ok", None)
    assert queue._PASS_LOCK.acquire(timeout=10)
    queue._PASS_LOCK.release()
    assert visited == [(conflict["strategy_id"], "quick_screen")]
    with get_db() as conn:
        states = queue.state_by_strategy(conn)
        assert set(states) == {"S-OLD"}
        assert states["S-OLD"]["status"] == "passed"
        assert conn.execute("SELECT COUNT(*) FROM gauntlet_events WHERE event_type='market_identity_repaired'").fetchone()[0] == 1


@pytest.mark.parametrize("mutation", [
    "UPDATE strategies SET stage='paper'",
    "UPDATE gauntlet_steps SET result_id='confirmed' WHERE step_key='quick_screen'",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.symbol','SOL')",
    "INSERT INTO trades(id,strategy,strategy_id,asset,direction,status,execution_type) "
    "SELECT 'open',id,id,'ETH','LONG','OPEN','paper' FROM strategies",
    "UPDATE strategies SET status='live_graduated'",
    "UPDATE strategies SET params=json_set(params,'$.rsi_period',10)",
    "UPDATE strategies SET symbol='SOL/USDT'",
    "UPDATE strategies SET pinned_backtest_id='other'",
    "UPDATE backtest_results SET symbol='SOL' WHERE result_id='screen'",
    "UPDATE backtest_results SET deleted_at='today' WHERE result_id='confirmed'",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.what_if',1)",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.execution_contract.execution_identity',json('{}'))",
    "UPDATE gauntlet_steps SET error_json='{\"reason_code\":\"holdout_review\"}' WHERE step_key='paper_promotion_gate'",
    "UPDATE gauntlet_steps SET status='running' WHERE step_key='walk_forward'",
    "UPDATE gauntlet_workflows SET status='cancelled'",
    "INSERT INTO backtest_results(strategy_id,result_id,result_type) SELECT id,'sealed','holdout' FROM strategies",
    "INSERT INTO approvals(approval_type,target_id,created_at,updated_at) SELECT 'promotion',id,'now','now' FROM strategies",
    "INSERT INTO gauntlet_events(workflow_id,event_type,created_at) SELECT id,'market_identity_repaired','now' FROM gauntlet_workflows",
])
def test_other_holds_or_uncertain_identity_never_restart(conflict: dict, mutation: str) -> None:
    with get_db() as conn:
        conn.execute(mutation)
    before = get_workflow_detail(conflict["id"])
    assert repair_market_conflicts() == 0
    assert get_workflow_detail(conflict["id"]) == before
    with get_db() as conn:
        assert json.loads(conn.execute("SELECT params FROM strategies WHERE id=?", (conflict["strategy_id"],)).fetchone()[0])["_asset"] == "BTC"


def test_operator_edit_between_review_and_write_wins(conflict: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.gauntlet import market_recovery

    review = market_recovery._corrected_params

    def edit(row: dict) -> dict | None:
        proposed = review(row)
        assert proposed is not None
        with get_db() as conn:
            conn.execute("UPDATE strategies SET timeframe='4h' WHERE id=?", (row["id"],))
        return proposed

    monkeypatch.setattr(market_recovery, "_corrected_params", edit)
    assert repair_market_conflicts() == 0
    assert get_workflow_detail(conflict["id"])["workflow"]["status"] == "blocked_operator"
    with get_db() as conn:
        row = conn.execute("SELECT params, timeframe FROM strategies WHERE id=?", (conflict["strategy_id"],)).fetchone()
        assert row["timeframe"] == "4h" and json.loads(row["params"])["_asset"] == "BTC"


def test_disabled_recovery_and_upgrade_preserve_history(conflict: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.gauntlet import settings

    with get_db() as conn:
        conn.execute(
            """UPDATE backtest_results SET config_json=json_set(config_json,
               '$.engine_version',?, '$.execution_contract.engine_version',?)""",
            (BACKTEST_ENGINE_VERSION - 1, BACKTEST_ENGINE_VERSION - 1),
        )
    with monkeypatch.context() as paused:
        paused.setattr(settings, "build_settings_snapshot", lambda: {"workflow": {"auto_quick_screen_enabled": False}})
        assert repair_market_conflicts() == 0
    assert repair_market_conflicts() == 1
    with get_db() as conn:
        assert all(json.loads(r[0])["engine_version"] == BACKTEST_ENGINE_VERSION - 1
                   for r in conn.execute("SELECT config_json FROM backtest_results"))
        snapshot = conn.execute("SELECT settings_snapshot_json FROM gauntlet_workflows WHERE id=?", (conflict["id"],)).fetchone()
        assert json.loads(snapshot[0])["engine_version"] == BACKTEST_ENGINE_VERSION
