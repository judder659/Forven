from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from forven.control_plane import status
from forven.db import get_db
from forven.routers.status import get_system_heartbeat


@pytest.fixture
def shell(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(status, "get_dashboard", lambda: {"execution_mode": "paper"})
    monkeypatch.setattr(status, "get_risk", lambda: {"kill_switch_active": True})
    trades = Mock(return_value=[{"id": "ex-123", "execution_type": "live"}])
    monkeypatch.setattr("forven.api_domains.trading.read_open_trades", trades)
    return trades


def test_shell_keeps_verified_exposure_without_hydrating_histories(
    shell: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for path in (
        "api_domains.tasks.get_agent_tasks", "api_domains.paper.get_paper_sessions",
        "api_domains.data.get_cached_datasets_stub", "api_domains.analytics.list_scanner_scans_stub",
        "api_domains.analytics.get_research_feed_metrics_stub", "control_plane.approvals.get_approvals_list",
    ):
        monkeypatch.setattr(f"forven.{path}", lambda **kwargs: pytest.fail("unneeded detail read"))
    result = get_system_heartbeat(view="shell")
    shell.assert_called_once_with(verify_exchange=None)
    assert set(result) == {
        "dashboard", "risk", "sentiment", "regime", "scanner_state",
        "open_trades", "nav_indicators", "unavailable",
    }
    assert result["unavailable"] == []
    assert result["risk"]["kill_switch_active"] is True
    assert result["nav_indicators"]["/live-trades"]["item_ids"] == ["ex-123"]
    assert result["open_trades"] == shell.return_value


@pytest.mark.parametrize("view", ["shell", "full"])
def test_heartbeat_risk_observes_position_reconciliation(
    shell: Mock, monkeypatch: pytest.MonkeyPatch, view: str,
) -> None:
    ledger = [{"id": "closed-on-refresh", "execution_type": "live"}]

    def reconcile(*, verify_exchange: bool | None) -> list[dict]:
        assert verify_exchange is None
        ledger.clear()
        return ledger

    shell.side_effect = reconcile
    monkeypatch.setattr(status, "get_risk", lambda: {"open_positions": len(ledger)})
    result = get_system_heartbeat(view=view)
    shell.assert_called_once_with(verify_exchange=None)
    assert result["open_trades"] == []
    assert result["risk"]["open_positions"] == 0


@pytest.mark.parametrize("view", ["shell", "full"])
def test_approval_badge_counts_all_actionable_rows_with_bounded_ids(shell: Mock, view: str) -> None:
    with get_db() as conn:
        conn.executemany(
            """INSERT INTO approvals (approval_type, target_type, status, target_id, expires_at, created_at, updated_at)
               VALUES ('strategy_promotion_approval', 'strategy', 'pending_approval', ?, ?, '2026-01-01', '2026-01-01')""",
            [(str(i), None) for i in range(213)] + [
                ("future", "2999-01-01"), ("legacy", ""), ("expired", "2001-01-01"), ("bad", "garbled"),
            ],
        )
        newest = conn.execute("SELECT id FROM approvals WHERE target_id = 'legacy'").fetchone()[0]
    result = get_system_heartbeat(view=view)
    indicator = result["nav_indicators"]["/agents"]
    assert indicator["count"] == 215
    assert indicator["summary"] == "215 approvals waiting"
    assert indicator["item_ids"] == [str(i) for i in range(newest, newest - 200, -1)]
    if view == "full":
        assert len(result["approvals"]) == 100


@pytest.mark.parametrize("bad", [RuntimeError("private"), None, {}, [None]])
def test_failed_refresh_never_reports_empty_exposure(shell: Mock, bad: Any) -> None:
    if isinstance(bad, Exception):
        shell.side_effect = bad
    else:
        shell.return_value = bad
    result = get_system_heartbeat(view="shell")
    assert result["unavailable"] == ["open_trades"]
    assert "private" not in str(result)
    assert result["open_trades"] is None
    assert result["risk"]["kill_switch_active"] is True
    assert not {"/live-trades", "/paper-trades"} & result["nav_indicators"].keys()


def test_shell_isolates_partial_errors(shell: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(status, "get_risk", Mock(side_effect=ValueError("private")))
    monkeypatch.setattr("forven.notifications.get_actionable_notification_summary", Mock(side_effect=OSError))
    result = get_system_heartbeat(view="shell")
    assert set(result["unavailable"]) == {"risk", "/diagnostics"}
    assert result["risk"] is None
    assert "private" not in str(result)
    assert "/diagnostics" not in result["nav_indicators"]
    assert result["nav_indicators"]["/live-trades"]["count"] == 1


def test_missing_shell_storage_returns_safe_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(status, "kv_read_scope", Mock(side_effect=sqlite3.OperationalError("private path")))
    with pytest.raises(HTTPException) as error:
        get_system_heartbeat(view="shell")
    assert error.value.status_code == 503
    assert "retry" in error.value.detail
    assert "private" not in error.value.detail


@pytest.mark.parametrize("age", [None, 125, -10, 1])
def test_dashboard_and_socket_agree_on_fresh_marks(
    forven_db: Path, monkeypatch: pytest.MonkeyPatch, age: int | None,
) -> None:
    daemon = {
        "last_tick_ts": time.time() - age if age is not None else None,
        "last_prices": {"BTC": 42, "ETH": -1, "SOL": True, "BAD": "Infinity"},
        "exchange_account": {"source": "paper", "accountValue": 500},
    }
    monkeypatch.setattr(status, "normalize_daemon_state", lambda **kwargs: daemon)
    result = status.get_dashboard()
    assert result["prices"] == ({"BTC": 42.0} if age == 1 else {})
    assert result["prices_as_of"] == daemon["last_tick_ts"]
