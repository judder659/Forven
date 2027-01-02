"""Reads stay independent of workflow execution and retain their existing scopes."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from forven import db, health_alerts, health_monitor, lab_db, notifications
from forven.agents import tools_assistant
from forven.control_plane import approvals
from forven.control_plane.models import ApprovalDecisionBody
from forven.portfolio import pool_access, pool_adoption, pool_receipts


def test_assistant_reads_bot_digest_without_model_or_wallet_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = {
        "id": "paper-1",
        "name": "Paper",
        "status": "idle",
        "runtime_status": "running",
        "execution_mode": "paper",
        "open_positions": 0,
        "closed_trades": 1,
        "realized_pnl": -1.25,
        "rule_params": {"internal": True},
    }
    monkeypatch.setattr(db, "list_bots", lambda: [bot])
    answer = json.loads(tools_assistant._tool_list_bots())
    assert answer["count"] == 1
    assert answer["bots"][0] == {
        "id": "paper-1",
        "name": "Paper",
        "model": None,
        "runtime_status": "running",
        "execution_mode": "paper",
        "open_positions": 0,
        "closed_trades": 1,
        "realized_pnl": -1.25,
        "live_wallet": None,
    }


def test_assistant_observes_current_alerts_and_actionable_notifications(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(health_alerts, "active_monitor", None)
    assert health_alerts.recent_alerts(5) == []
    monitor = health_monitor.HealthMonitor()
    for index in range(6):
        monitor.state.record_alert(
            health_monitor.HealthAlert(health_monitor.Severity.WARNING, "worker", str(index))
        )
    health_monitor.set_health_monitor(monitor)
    assert health_monitor.get_health_monitor() is monitor
    items = Mock(return_value=[{"title": "Review", "severity": "warning", "created_at": "now", "data": "private"}])
    monkeypatch.setattr(notifications, "list_notifications", items)
    monkeypatch.setattr(notifications, "get_notification_stats", lambda: {"unread": 10})

    result = json.loads(tools_assistant._tool_get_ops_overview())
    items.assert_called_once_with(limit=5, actionable=True)
    assert result["notifications"] == {
        "stats": {"unread": 10},
        "actionable": [{"title": "Review", "severity": "warning", "created_at": "now"}],
    }
    assert [alert["message"] for alert in result["recent_alerts"]] == ["5", "4", "3", "2", "1"]
    health_monitor.set_health_monitor(None)
    assert health_alerts.recent_alerts(5) == []


def test_lab_promotion_persists_the_exact_reviewed_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    persist = Mock(return_value=1)
    monkeypatch.setattr(lab_db, "replace_regime_containers", persist)
    rows = [{"regime": "RANGE_BOUND", "champion": {"strategy_id": "S1"}}]
    result = approvals._apply_regime_champion_promotion(
        {"id": 42, "payload": {"model_version_id": "M1", "container_payloads": rows}},
        ApprovalDecisionBody(),
    )
    persist.assert_called_once_with(program_id=None, model_version_id="M1", score_version="v1", regimes=rows)
    assert result == {"containers_persisted": 1, "model_version_id": "M1", "champion_changes": []}


def test_receipt_reads_and_unapproved_adoption_cannot_grant_access(forven_db: object) -> None:
    with db.get_db() as conn:
        assert pool_receipts.reporting_stages(conn, {"S1"}) is None
        with pytest.raises(ValueError, match="operator_transaction_required"):
            pool_adoption.adopt(conn, "old-cohort", actor="operator")
    with db.get_db_immediate() as conn:
        pool_access.write(conn, "forven:settings", {"live_allocator": "pool"})
        assert pool_receipts.reporting_stages(conn, {"S1"}) == {}
        with pytest.raises(ValueError, match="operator_transaction_required"):
            pool_adoption.adopt(conn, "old-cohort", actor="worker")
        with pytest.raises(ValueError, match="approval_missing_or_account_changed"):
            pool_access.permission(conn, "S1")
        assert not pool_receipts.kv(conn, pool_receipts.APPROVALS)
