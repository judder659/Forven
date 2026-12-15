"""A stopped worker does not prove the exchange closed every position."""

from unittest.mock import Mock

import pytest

from forven.bot_factory import manager


def test_kill_all_distinguishes_pending_failed_and_confirmed_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = ["paper", "live", "lost", "paused"]
    rows = Mock(return_value=[{"bot_id": bot_id} for bot_id in ids])
    audit = Mock()
    monkeypatch.setattr(manager, "get_running_bots", rows)
    monkeypatch.setattr(manager, "log_activity", audit)
    fleet = manager.BotManager()
    stop = Mock(side_effect=[
        {"status": "stopped", "flattened": []},
        {"status": "stopped", "flattened": [{"state": "closed"}, {"state": "pending"}, {"state": "failed"}]},
        ValueError("Could not verify the worker"),
        {"status": "stopped", "flattened": [{"state": "unrecognized"}]},
    ])
    monkeypatch.setattr(fleet, "stop_bot", stop)
    receipt = fleet.kill_all()
    rows.assert_called_once_with(include_paused=True)
    assert [call.args[0] for call in stop.call_args_list] == ids
    assert receipt == {
        "stopped": 3, "failed_stops": 1, "closed_positions": 1, "pending_closes": 1, "failed_closes": 2,
    }
    details = audit.call_args.args[3]
    assert details["stopped_count"] == 3
    assert details["failed_stops"] == 1
    assert details["pending_closes"] == 1
    assert details["failed_closes"] == 2
