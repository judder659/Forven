"""A bot decision must still refer to the same run and ledger after pricing."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from forven.bot_factory import circuit_breaker, engine, runner


@pytest.mark.parametrize("change", [
    "none", "owner", "owner_unreadable", "positions_unreadable", "equity_unreadable",
    "config_unreadable", "new_position", "new_equity", "mode", "limits", "stop",
    "wrong_lot", "wrong_ticker", "wrong_side", "close", "price_gap", "bad_price", "partial_equity", "bad_qty", "wallet", "paused", "removed_lot",
])
def test_recheck_before_dispatch(monkeypatch, change):
    bot = runner.BotRunner("B", parent_pid=1, run_id="abc")
    config = {"id": "B", "execution_mode": "paper", "max_position_pct": 5, "runtime_status": "running"}
    bot._config = config.copy()
    lot = {"trade_id": "one", "ticker": "BTC/USDT", "direction": "long", "qty": 1.0,
           "entry_price": 100.0, "execution_type": "paper"}
    closing = change.startswith("wrong_") or change in ("close", "removed_lot")
    positions = [lot] if closing else []
    equity = {"realized_pnl": 0, "peak_equity": 100000}
    owner = Mock(return_value="abc")
    monkeypatch.setattr(runner, "get_bot_run_id", owner)
    monkeypatch.setattr(runner, "get_bot", Mock(side_effect=OSError) if change == "config_unreadable" else lambda _: config.copy())
    monkeypatch.setattr(runner, "reconcile_bot_realized_pnl", lambda _: 0.0)
    monkeypatch.setattr(runner, "update_bot_equity_state", Mock())
    monkeypatch.setattr(runner, "log_bot_decision", Mock())
    monkeypatch.setattr(runner, "get_open_bot_positions", Mock(side_effect=OSError) if change == "positions_unreadable"
                        else lambda _: [p.copy() for p in positions])
    monkeypatch.setattr(runner, "get_bot_equity_state", Mock(side_effect=OSError) if change == "equity_unreadable"
                        else lambda _: {} if change == "partial_equity" else equity.copy())
    monkeypatch.setattr(circuit_breaker, "check_circuit_breaker", lambda _: True)
    monkeypatch.setattr(circuit_breaker, "check_llm_daily_cap", lambda _: True)
    monkeypatch.setattr("forven.bot_factory.memory.BotMemory", Mock())
    bot._fetch_market_snapshot = lambda: {"pairs": {"BTC/USDT": {"current_price": 100.0}}}
    trade = {"action": "SELL" if closing else "BUY", "ticker": "BTC/USDT", "qty": 1}
    if change == "bad_qty":
        trade["qty"] = float("inf")
    if closing:
        trade["trade_id"] = "gone" if change == "wrong_lot" else "one"
        if change == "wrong_ticker":
            trade["ticker"] = "ETH/USDT"
        if change == "wrong_side":
            trade["action"] = "COVER"
    decide = AsyncMock(return_value=engine.DecisionResult(action_type="trade", trade_data=trade))
    monkeypatch.setattr(engine, "run_decision_cycle", decide)
    bot._execute_open_routed = Mock(return_value=(None, None))
    bot._execute_close_routed = Mock(return_value=None)

    def price(_):
        if change == "owner":
            owner.return_value = "other"
        if change == "owner_unreadable":
            owner.side_effect = OSError
        if change == "mode":
            config["execution_mode"] = "live"
        if change == "wallet":
            config["live_wallet"] = "different"
        if change == "paused":
            config["runtime_status"] = "paused"
        if change == "removed_lot":
            positions.clear()
        if change == "new_position":
            positions.append(lot)
        if change == "limits":
            config["max_position_pct"] = 2
        if change == "new_equity":
            equity["realized_pnl"] = -1000
        if change == "stop":
            bot._shutdown = True
        if change == "price_gap":
            return 5500.0
        return float("nan") if change == "bad_price" else 100.0

    bot._fetch_live_price = price

    async def stop(_):
        bot._shutdown = True

    monkeypatch.setattr(asyncio, "sleep", stop)
    asyncio.run(bot._event_loop())
    assert bot._execute_open_routed.call_count == int(change == "none")
    assert bot._execute_close_routed.call_count == int(change == "close")
    if change.endswith("unreadable") and change != "owner_unreadable" or change == "partial_equity":
        decide.assert_not_awaited()
