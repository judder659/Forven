"""Tests for Revision 8 paper-to-live policy, 1-trade live verification, 4c stress, and 7a zero-net retirement."""

from __future__ import annotations

import json
import pytest

from forven import live_netting, paper_policy, shared_pool
from forven.db import get_db, init_db, kv_get, kv_set


def test_paper_policy_presets_checkpoints_and_rollback() -> None:
    init_db()
    old_pol = kv_get(paper_policy.POLICY_KV_KEY, None)
    old_hist = kv_get(paper_policy.POLICY_HISTORY_KV_KEY, None)
    try:
        # Balanced defaults
        bal = paper_policy.normalize_policy({"preset": "balanced"})
        assert paper_policy.pace_requirement(bal, 15.0)["need_trades"] == 5
        assert paper_policy.pace_requirement(bal, 15.0)["need_days"] == 3
        assert paper_policy.pace_requirement(bal, 6.0)["need_trades"] == 3
        assert paper_policy.pace_requirement(bal, 6.0)["need_days"] == 7
        assert paper_policy.pace_requirement(bal, 1.0)["need_trades"] == 1
        assert paper_policy.pace_requirement(bal, 1.0)["need_days"] == 14
        assert paper_policy.pace_requirement(bal, 1.0)["checkpoints"] == [1, 2, 4]

        # Repeated-review windows (n, 2n, 4n)
        req = paper_policy.pace_requirement(bal, 6.0)
        assert paper_policy.active_checkpoint(2, 7, req)["ready"] is False
        assert paper_policy.active_checkpoint(3, 6, req)["ready"] is False
        cp = paper_policy.active_checkpoint(6, 10, req)
        assert cp["ready"] is True
        assert cp["window"] == 6
        assert cp["skipped_windows"] == [3]

        # Save Faster, then Stricter, then rollback to Faster
        v1 = paper_policy.save_paper_policy({"preset": "faster"}, actor="test")
        assert v1["preset"] == "faster" and v1["regular_trades"] == 2
        v2 = paper_policy.save_paper_policy({"preset": "stricter"}, actor="test")
        assert v2["preset"] == "stricter" and v2["first_live_cycles"] == 2
        restored = paper_policy.rollback_paper_policy(v1["version_id"], actor="test")
        assert restored["preset"] == "faster"
        assert restored["version_id"] == v1["version_id"]
    finally:
        kv_set(paper_policy.POLICY_KV_KEY, old_pol)
        kv_set(paper_policy.POLICY_HISTORY_KV_KEY, old_hist)


def test_structural_trial_fit_tiers_and_normal_only() -> None:
    # At $1,000 equity, $150 basis, 1% risk, 5% stop -> $30 normal notional:
    # 25% ($7.50) fails $12 floor; 50% ($15.00) passes $12 entry & $14.25 stop exit -> picks 50%!
    fit_1k = paper_policy.structural_trial_fit(equity_usd=1000, stop_dist_pct=0.05, side="long")
    assert fit_1k["fit"] == "trial_fits"
    assert fit_1k["recommended_tier_pct"] == 50.0
    assert fit_1k["can_offer_normal_exception"] is False

    # At $250 equity, $125 basis, 1% risk, 8% stop -> $15.625 normal notional:
    # 75% ($11.72) < $12 -> normal_only, eligible for explicit "Choose normal size" exception!
    fit_250 = paper_policy.structural_trial_fit(equity_usd=250, stop_dist_pct=0.08, side="long")
    assert fit_250["fit"] == "normal_only"
    assert fit_250["can_offer_normal_exception"] is True

    # At $20 equity -> $18 basis -> $3.60 normal notional -> neither_fits, NO exception offered!
    fit_20 = paper_policy.structural_trial_fit(equity_usd=20, stop_dist_pct=0.05, side="long")
    assert fit_20["fit"] == "neither_fits"
    assert fit_20["can_offer_normal_exception"] is False


def test_no_approval_from_stage_or_unverified_closes() -> None:
    init_db()
    with get_db() as conn:
        conn.execute("BEGIN")
        rec={"state":"pending_trial","tier_pct":50,"required_cycles":1,"entered_at":"2026-01-01"}
        from forven.portfolio.pool_access import write,TRIALS
        write(conn,TRIALS,{"S_MISSING":rec})
        conn.execute("""INSERT INTO trades (id,strategy,strategy_id,asset,direction,entry_price,
            exit_price,opened_at,closed_at,execution_type,status,signal_data)
            VALUES ('T_MISSING','S_MISSING','S_MISSING','BTC','long',10,11,'2026-01-03','2026-01-04','live','CLOSED','{}')""")
        writes=conn.total_changes
        for sid in ("S_MISSING","S_UNKNOWN"):
            assert paper_policy.trial_entry_permission(sid,conn=conn)[1]==0
        assert conn.total_changes==writes
        conn.rollback()


def test_r_cycle_metrics_and_adverse_4c_stress() -> None:
    trades = [
        {"id": "T1", "pnl_usd": -2.0, "signal_data": {"sizing_loss_at_stop_usd": 1.0}, "actual_cost_usd": 0.2, "modeled_cost_usd": 0.1},
        {"id": "T2", "pnl_usd": -2.0, "signal_data": {"sizing_loss_at_stop_usd": 1.0}, "actual_cost_usd": 0.2, "modeled_cost_usd": 0.1},
        {"id": "T3", "pnl_usd": -1.5, "signal_data": {"sizing_loss_at_stop_usd": 1.0}, "actual_cost_usd": 0.2, "modeled_cost_usd": 0.1},
    ]
    shadow = paper_policy.evaluate_r_cycle_metrics(trades, policy={"r_loss_holds_enabled": False})
    assert shadow["cumulative_r"] == -5.5
    assert shadow["holds"] == []
    assert len(shadow["warnings"]) >= 2  # cumulative_r_loss + cost_overrun_streak

    enforced = paper_policy.evaluate_r_cycle_metrics(trades, policy={"r_loss_holds_enabled": True})
    assert len(enforced["holds"]) == 1 and "cumulative_r_loss" in enforced["holds"][0]

    stress = shared_pool.adverse_stop_stress_usd(
        [{"asset": "AVAX", "direction": "short", "notional_usd": 25.0, "risk_usd": 1.50}],
        gap_pct=0.5,
        slip_pct=10.0,
    )
    assert stress["total_outage_stress_usd"] == pytest.approx(1.63, abs=0.02)
    assert stress["total_adverse_stop_stress_usd"] == pytest.approx(26.5 * 1.005 * 1.1 - 25, abs=0.01)


def test_retire_offsetting_legs_atomic_zero_net(monkeypatch) -> None:
    init_db()
    live_netting._ensure_schema()
    with get_db() as conn:
        conn.execute("DELETE FROM live_netting_mismatch WHERE coin='TESTZ'")
        conn.execute("DELETE FROM trades WHERE id IN ('T_Z_L', 'T_Z_S')")
        conn.execute("DELETE FROM portfolio_positions WHERE trade_id IN ('T_Z_L', 'T_Z_S')")
        for tid, direction in (("T_Z_L", "long"), ("T_Z_S", "short")):
            conn.execute(
                """INSERT INTO trades
                   (id, strategy, strategy_id, asset, direction, status, execution_type, book,
                    entry_price, fill_entry_price, size, opened_at, signal_data)
                   VALUES (?, ?, ?, 'TESTZ', ?, 'OPEN', 'live', 'main',
                           100.0, 100.0, 1.0, '2026-12-24T10:00:00+00:00', '{"netting": true}')""",
                (tid, f"S_{tid}", f"S_{tid}", direction),
            )

    with pytest.raises(ValueError, match="RETIRE ZERO NET"):
        live_netting.retire_offsetting_legs("TESTZ", mark_price=105.0, confirm="NO")

    import time
    from forven import scanner
    from forven.exchange import hyperliquid
    monkeypatch.setattr(live_netting,"_stop_account",lambda _: "account")
    monkeypatch.setattr(scanner,"_live_size_step",lambda _:0.01)
    monkeypatch.setattr(live_netting,"exchange_positions",lambda _: {})
    monkeypatch.setattr(hyperliquid,"get_open_orders",lambda **_:[])
    with pytest.raises(ValueError,match="supplied"):
        live_netting.retire_offsetting_legs("TESTZ",mark_price=105,confirm="RETIRE ZERO NET")
    with pytest.raises(ValueError,match="halt"):
        live_netting.retire_offsetting_legs("TESTZ",confirm="RETIRE ZERO NET")
    old=kv_get("system_state",{})
    daemon=kv_get("daemon_state",{})
    try:
        kv_set("system_state",{"paused":True,"paused_at":"2026-12-24T10:00:00Z"})
        with get_db() as conn:
            conn.execute("UPDATE trades SET signal_data=? WHERE asset='TESTZ'",(json.dumps({"netting":True,
                "netting_account":"account","entry_finalization_state":"finalized_direct"}),))
            conn.execute("""INSERT INTO portfolio_positions(trade_id,asset,direction,strategy,strategy_id,risk_pct,
                entry_price,opened_at,execution_type,book) SELECT id,asset,direction,strategy,strategy_id,0.01,
                entry_price,opened_at,execution_type,book FROM trades WHERE asset='TESTZ'""")
        with pytest.raises(ValueError,match="mark"):
            live_netting.retire_offsetting_legs("TESTZ",confirm="RETIRE ZERO NET")
        kv_set("daemon_state",{"last_tick_ts":time.time(),"last_prices":{"TESTZ":105}})
        res=live_netting.retire_offsetting_legs("TESTZ",confirm="RETIRE ZERO NET")
    finally:
        kv_set("system_state",old)
        kv_set("daemon_state",daemon)
    assert res["pairs_retired"] == 1
    assert set(res["trade_ids"]) == {"T_Z_L", "T_Z_S"}
    assert res["net_unit_effect"] == 0.0
    assert res["net_cash_effect"] == 0.0

    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, status, pnl_usd, signal_data FROM trades WHERE id IN ('T_Z_L', 'T_Z_S') ORDER BY id"
        ).fetchall()
    assert len(rows) == 2
    assert all(r["status"] == "CLOSED" for r in rows)
    assert sum(float(r["pnl_usd"]) for r in rows) == pytest.approx(0.0)
    assert all(json.loads(r["signal_data"]).get("emergency_ledger_adjustment") is True for r in rows)


def test_preview_and_audit_run_cleanly_read_only() -> None:
    init_db()
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO strategies (id, name, symbol, timeframe, stage, status, params) "
            "VALUES ('S_PAPER_PREVIEW', 'Paper Preview', 'BTC/USDT', '4h', 'paper', 'paper', '{}')"
        )
    prev = paper_policy.preview_paper_policy({"preset": "faster"})
    assert prev["total_paper_strategies"] >= 1
    assert prev["candidate_policy"]["preset"] == "faster"
    audit = paper_policy.audit_paper_evidence()
    assert audit["counts"]["total_paper"] >= 1
