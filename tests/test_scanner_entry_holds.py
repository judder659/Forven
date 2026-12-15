"""A hold prevents new exposure. It must never suppress management of a position."""

import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pytest

from forven import db, execution_observations, scanner

REASON = "Execution differs from its promotion backtest: engine changed; revalidation required"


def _row(stage: str = "paper") -> dict:
    return {
        "strategy_id": "S-TEST",
        "strategy": {"stage": stage, "from_db": True, "asset": "BTC", "execution_identity_error": REASON},
        "signal": {"entry_signal": True},
    }


def _trade(canonical: str | None, status: str, lane: str) -> None:
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO trades (id,strategy,strategy_id,asset,direction,entry_price,size,leverage,status,"
            "execution_type,signal_data) VALUES ('a','S-TEST',?,'ETH','long',100,1,2,?,?,'{}')",
            (canonical, status, lane),
        )


@pytest.fixture
def replay(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(scanner, "_paper_kernel_execution_enabled", lambda: True)
    monkeypatch.setattr(scanner, "_live_kernel_execution_enabled", lambda: True)
    monkeypatch.setattr(scanner, "_paper_container", lambda *args: None)
    walk = Mock(return_value=["managed"])
    monkeypatch.setattr(scanner, "manage_positions_via_kernel", walk)
    return walk


@pytest.mark.parametrize("stage", ["paper", "live_graduated"])
@pytest.mark.parametrize("history", [None, "CLOSED", "FAILED"])
def test_flat_hold_keeps_the_actual_refusal_without_a_kernel_replay(
    replay: Mock, stage: str, history: str | None,
) -> None:
    if history:
        _trade("S-TEST", history, "live")
    item = _row(stage)
    item["signal_result_ids"] = {
        kind: db.record_signal_result("S-TEST", "BTC", kind, matched=True, block_reason="evaluation_only")
        for kind in ("entry", "exit")
    }
    diagnostics = {}
    assert scanner._apply_execution_action_item(item, 1000, diagnostics) == []
    replay.assert_not_called()
    assert diagnostics["S-TEST"]["outcome"] == "blocked"
    assert diagnostics["S-TEST"]["blocked_reason"] == REASON
    with db.get_db() as conn:
        evaluations = {r["signal_type"]: (r["executed"], r["block_reason"]) for r in conn.execute(
            "SELECT * FROM scanner_signal_results WHERE strategy_id='S-TEST'"
        )}
    assert evaluations == {"entry": (0, REASON), "exit": (0, "no_actionable_position_or_order")}


@pytest.mark.parametrize("canonical", ["S-TEST", None, ""])
@pytest.mark.parametrize("stage,lane", [("paper", "paper"), ("live_graduated", "live"), ("live_graduated", "paper")])
def test_cross_asset_holdings_keep_the_priority_exit_lane(
    replay: Mock, stage: str, lane: str, canonical: str | None,
) -> None:
    _trade(canonical, "OPEN", lane)
    assert "S-TEST" in scanner._open_position_strategy_ids()
    assert scanner._apply_execution_action_item(_row(stage), 1000, {}) == ["managed"]
    replay.assert_called_once()


@pytest.mark.parametrize("situation", ["current", "pending", "exits_only", "no_snapshot", "read_failed", "race"])
def test_only_skip_confirmed_flat_books_on_a_known_entry_hold(
    replay: Mock, monkeypatch: pytest.MonkeyPatch, situation: str,
) -> None:
    item = _row("live_graduated")
    if situation == "current":
        item["strategy"]["execution_identity_error"] = None
    elif situation == "pending":
        _trade("S-TEST", "PENDING", "live")
    elif situation == "exits_only":
        item["strategy"]["manage_live_exits_only"] = True
    elif situation == "no_snapshot":
        monkeypatch.setattr(execution_observations, "trade_snapshot", lambda sid: None)
    elif situation == "read_failed":
        monkeypatch.setattr(scanner, "_get_open_trades", Mock(side_effect=sqlite3.OperationalError("busy")))
    else:
        # The best-effort audit snapshot can predate a newly recorded open.
        monkeypatch.setattr(execution_observations, "trade_snapshot", lambda sid: {})
        _trade("S-TEST", "OPEN", "live")
    assert scanner._apply_execution_action_item(item, 1000, {}) == ["managed"]
    replay.assert_called_once()


def test_a_new_validation_releases_the_hold_on_the_very_next_item(replay: Mock) -> None:
    item = _row()
    diagnostics = {}
    scanner._apply_execution_action_item(item, 1000, diagnostics)
    replay.assert_not_called()
    item["strategy"]["execution_identity_error"] = None
    assert scanner._apply_execution_action_item(item, 1000, {}) == ["managed"]
    replay.assert_called_once()
