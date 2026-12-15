"""Historical review records must never silently grant live trading permission."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from forven import brain, db, diagnostics, roster, scanner, util


def _insert(sid: str, stage: str | None, status: str | None = None, owner: str = "ceo") -> None:
    with db.get_db() as conn:
        conn.execute("""
            INSERT INTO strategies(id,name,type,runtime_type,symbol,timeframe,params,stage,status,owner,created_at,updated_at)
            VALUES (?,?,'rsi_momentum','rsi_momentum','BTC/USDT','1h','{}',?,?,?,'2026-02-01','2026-02-01')
        """, (sid, sid, stage, status if status is not None else stage, owner))


def _strategy(sid: str) -> dict:
    with db.get_db() as conn:
        return dict(conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone())


@pytest.mark.parametrize("label", ["review", "ceo_review", "ceoreview", "ceo-review"])
def test_retired_alias_is_never_a_live_stage_on_create_read_or_restart(forven_db: Path, label: str) -> None:
    _insert("S00041", label, owner="risk-manager")
    _insert("S00042", None, status=label.upper())
    with db.get_db() as conn:
        minted, _, _ = db.create_strategy_container(
            conn, "Manual", "ema_cross", "BTC/USDT", "1h", {}, stage=label,
        )
    for normalizer in (roster.normalize_stage_key, util.normalize_stage, brain._normalize_stage):
        assert normalizer(label) == "quick_screen"
    assert _strategy(minted)["stage"] == "quick_screen"
    db.init_db()
    for sid in ("S00041", "S00042", minted):
        record = _strategy(sid)
        assert record["stage"] == record["status"] == "quick_screen"
        assert record["owner"] == "simulation-agent"
        assert "review" in record["status_reason"].lower()
        assert sid not in scanner._load_deployed_strategies()


def test_ownership_cannot_grant_new_permissions_or_approve_pending_deployments(forven_db: Path) -> None:
    stages = ("quick_screen", "gauntlet", "paper", "archived", "rejected", "backtest_failed", "live_graduated")
    for i, stage in enumerate(stages, 1):
        _insert(f"S{i:05d}", stage)
    _insert("S00040", "deployed")
    _insert("S00041", "quick_screen", status="ceo_review")
    _insert("S00042", "live_graduated", status="review")
    with db.get_db() as conn:
        conn.execute("INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES('S00007','active',0.15)")
    approvals = [db.insert_approval("deploy_strategy", target_id="S00001", status=state)
                 for state in ("pending", "pending_approval", "denied", "approved")]
    before = [db.get_approval(key) for key in approvals]
    for _ in range(2):
        db.init_db()
    for i, stage in enumerate(stages, 1):
        actual = _strategy(f"S{i:05d}")
        assert actual["stage"] == actual["status"] == stage
    assert _strategy("S00040")["stage"] == "live_graduated"
    assert _strategy("S00041")["status"] == "quick_screen"
    assert _strategy("S00042")["stage"] == _strategy("S00042")["status"] == "live_graduated"
    assert [db.get_approval(key) for key in approvals] == before
    with db.get_db() as conn:
        assert tuple(conn.execute("SELECT state,size_pct FROM strategy_probation").fetchone()) == ("active", 0.15)


def test_existing_review_exposure_keeps_close_dispatch_without_permission_to_reopen(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = "S00042"
    _insert(sid, "review")
    with db.get_db() as conn:
        conn.execute("""
            INSERT INTO trades(id,strategy,strategy_id,asset,direction,entry_price,fill_entry_price,
                               size,risk_pct,leverage,status,execution_type,signal_data,opened_at)
            VALUES('E0099',?,'','BTC','long',100,100,1,0.01,1,'OPEN','live',?,'2026-01-01')
        """, (sid, json.dumps({"entry_exchange_order_id": "901"})))
    db.init_db()
    strategy = scanner._load_deployed_strategies()[sid]
    assert strategy["stage"] == "quick_screen"
    assert strategy["manage_live_exits_only"]
    assert "exit" in strategy["execution_identity_error"].lower()
    assert scanner._is_live_kernel_stage(strategy)
    assert not scanner._is_kernel_paper_strategy(strategy)
    assert [row["id"] for row in scanner._get_open_trades(sid)] == ["E0099"]

    # No fallback engine can reopen the position, but a protective exit is still actionable.
    direct = Mock(return_value={"_close_reconcile_state": "confirmed"})
    close = Mock(return_value=None)
    monkeypatch.setattr(scanner, "_execute_direct", direct)
    monkeypatch.setattr(scanner, "_close_trade_db", close)
    monkeypatch.setattr(scanner, "release", Mock())
    monkeypatch.setattr(scanner, "_paper_test_local_execution_for", lambda _: False)
    monkeypatch.setattr(scanner, "_retire_trade_protection_orders", Mock(return_value=[]))
    strategy["params"]["take_profit_pct"] = 1.5
    scanner.manage_positions(sid, strategy, {"price": 102.0, "entry_signal": False}, account_equity=1_000)
    assert direct.call_args.kwargs["action"] == "close" and direct.call_args.kwargs["trade_id"] == "E0099"
    close.assert_called_once()
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET status='CLOSED' WHERE id='E0099'")
    scanner.manage_positions(sid, strategy, {"price": 102.0, "entry_signal": True}, account_equity=1_000)
    direct.assert_called_once()
    assert sid not in scanner._load_deployed_strategies()


@pytest.mark.parametrize("stage", ["live_review", "deploy_requested", "deployment_pending"])
def test_stage_prefix_never_substitutes_for_actual_live_admission(forven_db: Path, stage: str) -> None:
    _insert("S00042", stage, owner="risk-manager")
    assert "S00042" not in scanner._load_deployed_strategies()
    assert scanner._normalize_strategy_stage(stage) not in {"deployed", "live_graduated"}


def test_old_auto_approval_marker_is_reported_without_demoting_or_mutating_an_operator_decision(
    forven_db: Path,
) -> None:
    from forven.api import app

    _insert("S00042", "live_graduated", owner="risk-manager")
    _insert("S00043", "live_graduated", owner="risk-manager")
    marker = db.insert_approval("deploy_strategy", target_id="S00042", status="approved", decision="approved",
                                feedback="Auto-approved: CEO review removed")
    db.insert_approval("deploy_strategy", target_id="S00043", status="approved", decision="approved",
                       feedback="Approved by operator")
    before = db.get_approval(marker)
    client = TestClient(app, raise_server_exceptions=False)
    try:
        response = client.get("/api/diagnostics/snapshot")
    finally:
        client.close()
    assert response.status_code == 200
    [check] = [item for item in response.json()["checks"] if item["name"] == "legacy_deployments"]
    assert check["status"] == diagnostics.WARN
    assert "S00042" in check["summary"] and "S00043" not in str(check)
    assert _strategy("S00042")["stage"] == "live_graduated"
    assert db.get_approval(marker) == before


@pytest.mark.parametrize("stage", ["review", "ceo_review", "deploy_requested", "live_review", "quick_screen"])
def test_kernel_applier_rejects_a_review_or_exit_only_strategy_before_live_sizing(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    from forven.strategies.paper_reconcile import ReconcileAction

    risk = Mock(return_value=(False, 0.0, "no placement in test"))
    monkeypatch.setattr("forven.exchange.risk.can_open", risk)
    volume = Mock(side_effect=AssertionError("review should not query the live market"))
    monkeypatch.setattr("forven.live_liquidity.volume_floor", volume)
    placed = Mock(side_effect=AssertionError("review is not authority to trade"))
    monkeypatch.setattr(scanner, "_execute_direct", placed)
    message = scanner._kernel_open_live_trade(
        "S00001", {"asset": "BTC", "stage": stage, "manage_live_exits_only": stage == "quick_screen"},
        ReconcileAction("open", "long", "2025-01-01T00:00:00+00:00",
                        position={"entry_price": 100.0, "size_fraction": 0.5}),
        sizing_equity=1_000, leverage=2,
    )
    assert message and "BLOCKED" in message
    placed.assert_not_called()
    risk.assert_not_called()
    volume.assert_not_called()


def test_local_test_mode_never_books_an_inherited_live_exit_as_a_simulated_fill(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scanner, "_paper_test_local_execution_for", lambda _: True)
    placed, filled, closed = Mock(), Mock(), Mock()
    monkeypatch.setattr(scanner, "_execute_direct", placed)
    monkeypatch.setattr(scanner, "_update_trade_fill", filled)
    monkeypatch.setattr(scanner, "_close_trade_db", closed)
    monkeypatch.setattr(scanner, "_get_open_trades", lambda _: [{
        "id": "E9090", "direction": "long", "size": 1, "entry_price": 100, "asset": "BTC",
        "execution_type": "live", "signal_data": {"entry_exchange_order_id": "981"},
    }])
    scanner.manage_positions(
        "S00001", {"asset": "BTC", "stage": "quick_screen", "manage_live_exits_only": True,
                   "params": {"take_profit_pct": 1.5}},
        {"price": 102, "entry_signal": False}, account_equity=1_000,
    )
    placed.assert_not_called()
    filled.assert_not_called()
    closed.assert_not_called()


def test_simulation_gate_bypass_cannot_reach_live_sizing(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scanner, "_paper_test_bypass_gates_enabled", lambda: True)
    monkeypatch.setattr(scanner, "_paper_test_local_execution_for", lambda _: False)
    monkeypatch.setattr(scanner, "_get_open_trades", lambda _: [])
    sizing = Mock(return_value=(None, {"reason": "no live sizing allowed"}))
    monkeypatch.setattr(scanner, "_live_sizing_slice", sizing)
    placed = Mock(side_effect=AssertionError("unapproved strategy dispatched"))
    monkeypatch.setattr(scanner, "_execute_direct", placed)
    diagnostics = {}
    scanner.manage_positions(
        "S00001", {"asset": "BTC", "stage": "review", "params": {}},
        {"price": 102, "entry_signal": True}, account_equity=1_000, diagnostics=diagnostics,
    )
    sizing.assert_not_called()
    placed.assert_not_called()
    assert diagnostics["S00001"]["execution_decision"] == "blocked"
    assert "stage" in diagnostics["S00001"]["blocked_reason"]
