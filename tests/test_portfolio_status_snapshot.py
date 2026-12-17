"""Portfolio telemetry must read the daemon's REAL risk snapshot (2026-07-06).

The agent tools (get_portfolio_status / get_ops_overview), the Brain context
formatter, and the risk-audit prompt all read KV key "status" with camelCase
fields that NOTHING ever writes — so every consumer reported
equity=0/HWM=0/daily_pnl=0 while the ledger accrued real losses (7 bug reports
in one evening, incl. a CRITICAL "hiding a daily-loss breach"). They now read
the daemon_state risk tick via forven.portfolio_status.
"""

from __future__ import annotations

import json
import time

import pytest

from forven.db import kv_set
from forven.portfolio_status import portfolio_status_snapshot


def _seed_daemon_state():
    kv_set(
        "daemon_state",
        {
            "running": True,
            "account_equity": 987.65,
            "exchange_account": {"source": "books_only", "accountValue": 987.65},
            "risk": {
                "high_water_mark": 1100.0,
                # The daemon saves the exact ratios returned by the risk tick.
                "daily_pnl_pct": -0.0588,
                "drawdown_pct": 0.1013,
                "kill_switch": True,
                "daily_halt": True,
            },
            "last_scan": "2026-07-06T22:00:00+00:00",
        },
    )


def test_snapshot_reads_daemon_state(forven_db):
    _seed_daemon_state()
    snap = portfolio_status_snapshot()
    assert snap["equity_available"] is True
    assert snap["account_equity"] == 987.65
    assert snap["high_water_mark"] == 1100.0
    assert snap["drawdown_pct"] == 10.13
    assert snap["daily_pnl_pct"] == -5.88
    assert snap["kill_switch_active"] is True
    assert snap["daily_halt"] is True
    assert snap["equity_source"] == "books_only"


def test_snapshot_distinguishes_no_telemetry_from_flat_book(forven_db):
    snap = portfolio_status_snapshot()
    assert snap["equity_available"] is False
    assert snap["account_equity"] == 0.0
    assert snap["kill_switch_active"] is False


def test_agent_tool_surfaces_real_values(forven_db):
    _seed_daemon_state()
    from forven.agents.tools_assistant import _tool_get_portfolio_status

    out = json.loads(_tool_get_portfolio_status())
    assert out["account_equity"] == 987.65
    assert out["high_water_mark"] == 1100.0
    assert out["kill_switch_active"] is True
    assert out["daily_halt"] is True
    # the dead camelCase-sourced fields must be gone
    assert "daily_pnl" not in out
    assert out["daily_pnl_pct"] == -5.88


def test_ops_overview_risk_block_uses_snapshot(forven_db):
    _seed_daemon_state()
    from forven.agents.tools_assistant import _tool_get_ops_overview

    out = json.loads(_tool_get_ops_overview())
    risk = out.get("risk") or {}
    assert risk.get("account_equity") == 987.65
    assert risk.get("kill_switch_active") is True
    assert risk.get("daily_pnl_pct") == -5.88


def test_brain_context_section_renders_real_values(forven_db):
    _seed_daemon_state()
    from forven.context import _format_portfolio_status

    text = _format_portfolio_status()
    assert "KILL SWITCH ACTIVE" in text
    assert "$987.65" in text
    assert "10.13%" in text
    assert "-5.88%" in text


def _open_trade(trade_id, asset, execution_type, source=None, opened_at="2026-11-10T00:00:00+00:00"):
    from forven.db import get_db

    with get_db() as conn:
        conn.execute(
            "INSERT INTO trades (id, strategy, strategy_id, asset, direction, entry_price, size, status, "
            "execution_type, source, opened_at) VALUES (?, ?, ?, ?, 'long', 100, 1, 'OPEN', ?, ?, ?)",
            (trade_id, f"S-{trade_id}", f"S-{trade_id}", asset, execution_type, source, opened_at),
        )


def test_agent_tool_separates_live_exposure_from_paper_books(forven_db):
    """The risk audit read a newest-first cut of 25 open positions with no book
    on them. With hundreds of paper legs open it saw paper only, and reported
    paper losses as a daily-loss breach the live guard had missed."""
    _seed_daemon_state()
    from forven.agents.tools_assistant import _tool_get_portfolio_status

    _open_trade("L1", "ETH", "live", opened_at="2026-11-01T00:00:00+00:00")  # the oldest position
    for i in range(40):
        _open_trade(f"P{i}", f"C{i}", "paper")
    _open_trade("B1", "SOL", "paper", source="bot:momentum")

    out = json.loads(_tool_get_portfolio_status())

    assert out["open_position_count"] == 42
    assert out["open_positions_by_book"] == {"live": 1, "paper": 40, "bot_paper": 1}
    # Every live position is listed, first; paper is a sample.
    assert out["open_positions"][0]["book"] == "live"
    assert out["open_positions"][0]["asset"] == "ETH"
    assert out["open_positions"][0]["strategy_id"] == "S-L1"
    assert len(out["open_positions"]) == 26
    assert {row["book"] for row in out["open_positions"][1:]} <= {"paper", "bot_paper"}
    assert "LIVE exchange account only" in out["scope"]


def test_agent_tool_reports_the_limits_in_force(forven_db, monkeypatch):
    _seed_daemon_state()
    from forven.agents.tools_assistant import _tool_get_portfolio_status
    from forven.exchange import risk

    monkeypatch.setattr(
        risk, "_get_risk_limits",
        lambda: {"max_risk_per_trade": 0.01, "daily_loss_limit": 0.03, "max_drawdown": 0.05},
    )
    out = json.loads(_tool_get_portfolio_status())
    assert out["risk_limits"] == {
        "max_risk_per_trade_pct": 1.0,
        "max_daily_loss_pct": 3.0,
        "max_drawdown_pct": 5.0,
    }

    def _unavailable():
        raise RuntimeError("limits unavailable")

    monkeypatch.setattr(risk, "_get_risk_limits", _unavailable)
    assert json.loads(_tool_get_portfolio_status())["risk_limits"] is None


def test_agent_drawdown_and_daily_figures_match_daemon_units(forven_db: object) -> None:
    from forven.portfolio_status import risk_summary

    kv_set("daemon_state", {"running": True, "account_equity": 1018.976096, "risk": {
        "high_water_mark": 1026.945178, "drawdown_pct": 0.007760, "daily_pnl_pct": -0.004925,
    }})
    snapshot = portfolio_status_snapshot()
    assert snapshot["drawdown_pct"] == 0.776
    assert snapshot["daily_pnl_pct"] == -0.4925
    assert "drawdown 0.78%" in risk_summary(snapshot)
    kv_set("daemon_state", {"account_equity": 99, "risk": {"high_water_mark": 100, "daily_pnl_pct": 1.1}})
    snapshot = portfolio_status_snapshot()
    assert snapshot["daily_pnl_pct"] == 110 and snapshot["drawdown_pct"] == 1
    kv_set("daemon_state", {"risk": {"drawdown_pct": "nan", "daily_pnl_pct": True}})
    snapshot = portfolio_status_snapshot()
    assert snapshot["daily_pnl_pct"] is None and snapshot["drawdown_pct"] is None
    assert "daily PnL unavailable" in risk_summary(snapshot)


def test_live_mark_and_strategy_stop_do_not_use_stale_prices(forven_db: object) -> None:
    from forven.agents.tools_assistant import _tool_get_portfolio_status
    from forven.db import get_db

    _open_trade("L1", "BTC", "live")
    _open_trade("P1", "BTC", "paper")
    with get_db() as conn:
        signal = {"kernel_managed": True, "stop_loss_price": 90, "effective_stop_price": 99, "private": "omit-me"}
        conn.execute("UPDATE trades SET signal_data=?, fill_entry_price=80 WHERE id='L1'", (json.dumps(signal),))
    now = time.time()
    for stamp, available in ((now - 1, True), (now - 200, False), (now + 60, False)):
        kv_set("daemon_state", {"running": True, "last_tick_ts": stamp, "last_prices": {"BTC": 100}})
        output = json.loads(_tool_get_portfolio_status())
        assert "omit-me" not in json.dumps(output)
        live, paper = output["open_positions"]
        assert live["trade_id"] == "L1" and live["strategy_stop_price"] == 99
        assert live["mark_price"] == (100 if available else None)
        assert live["distance_to_stop_pct"] == (1 if available else None)
        assert live["price_return_pct"] == (25 if available else None)
        assert output["mark_time_unix"] == (stamp if available else None)
        assert "distance_to_stop_pct" not in paper


def test_short_stop_direction_and_manual_intervention() -> None:
    from forven.portfolio_status import live_trade_marks

    signal = {"stop_loss_price": 105, "stop_loss_source": "manual", "kernel_managed": True, "effective_stop_price": 99}
    trade = {"asset": "BTC/USDT", "entry_price": 125, "direction": "short", "signal_data": signal}
    marks = live_trade_marks(trade, {"BTC": 100})
    assert marks["price_return_pct"] == 20 and marks["distance_to_stop_pct"] == 5
    assert live_trade_marks(trade, {"BTC": 110})["distance_to_stop_pct"] < 0
    signal["manual_pause"] = True
    assert live_trade_marks(trade, {"BTC": 100})["distance_to_stop_pct"] is None


def test_audit_uses_effective_guards_and_separates_multiple_books(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import brain, live_netting
    from forven.agents.tools_assistant import _tool_get_settings_overview
    from forven.context import _format_portfolio_status
    from forven.exchange import risk

    _seed_daemon_state()
    _open_trade("L1", "ETH", "live")
    _open_trade("P1", "BTC", "paper")
    kv_set("forven:settings", {"max_concurrent_positions": 5, "max_drawdown_pct": 30, "max_daily_loss": 500})
    monkeypatch.setattr(risk, "_get_risk_limits", lambda: {
        "max_risk_per_trade": 0.01, "daily_loss_limit": 0.03, "max_drawdown": 0.05})
    monkeypatch.setattr(live_netting, "enabled", lambda: True)
    monkeypatch.setattr(live_netting, "slot_state", lambda *a, **kw: None)
    tasks = []
    monkeypatch.setattr(brain, "assign_task", lambda **kw: tasks.append(kw))
    monkeypatch.setattr(brain, "log_activity", lambda *a, **kw: None)
    brain.assign_risk_audit()
    for text in (tasks[0]["description"], _format_portfolio_status()):
        assert "1 live and 1 simulated" in text
        assert "3% daily loss, 5% drawdown and 1% per trade" in text
        assert "slot usage unavailable" in text and "$500" not in text
        assert "30% kill" not in text and "archive strategy immediately" not in text
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {"max_concurrent_positions": 5, "test_secret": "omit-me"})
    report = json.loads(_tool_get_settings_overview())
    assert report["live_capacity"]["mode"] == "netting_slots" and not report["live_capacity"]["available"]
    assert report["effective_risk_limits_pct"]["max_daily_loss_pct"] == 3
    assert "test_secret" not in report
    monkeypatch.setattr(live_netting, "enabled", lambda: False)
    assert portfolio_status_snapshot()["live_capacity"]["limit"] == 5
