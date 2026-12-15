"""Risk checks and exits stay active when entry decisions are disabled."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import signal
from unittest.mock import AsyncMock, Mock

import pytest

from forven.bot_factory import circuit_breaker, engine, runner


@pytest.mark.parametrize("pause", [
    "daily", "already_daily", "manual", "circuit", "cap_unreadable", "outside",
    "follow_unavailable", "missing_mark", "bad_mark", "drawdown", "bad_drawdown",
])
def test_only_fresh_marks_can_trigger_protection_during_a_pause(monkeypatch: pytest.MonkeyPatch, pause: str) -> None:
    bot = runner.BotRunner("B", parent_pid=1, run_id="abc")
    cfg = {"id": "B", "runtime_status": "running", "execution_mode": "paper", "capital_allocation": 1000}
    if pause in {"already_daily", "manual"}:
        cfg.update(runtime_status="paused", error_message="Daily LLM cap reached: 30 calls" if pause == "already_daily" else "Operator")
    if pause == "follow_unavailable":
        cfg.update(bot_type="signal", rule_params={"strategy_id": "S1"})
        bot._load_followed_trades = Mock(side_effect=OSError)
    if pause == "bad_drawdown":
        cfg["max_drawdown_pct"] = float("nan")
    bot._config = cfg.copy()
    position = {"ticker": "BTC/USDT", "trade_id": "lot", "qty": 1, "entry_price": 100.0,
                "direction": "long", "stop_loss_price": 95.0, "current_price": 92.0}
    monkeypatch.setattr(runner, "get_bot_run_id", lambda _: "abc")
    monkeypatch.setattr(runner, "get_bot", lambda _: cfg.copy())
    monkeypatch.setattr(runner, "get_bot_equity_state", lambda _: {"realized_pnl": 0.0, "peak_equity": 1000})
    monkeypatch.setattr(runner, "get_open_bot_positions", lambda _: [position.copy()])
    monkeypatch.setattr(runner, "reconcile_bot_realized_pnl", lambda _: 0.0)
    monkeypatch.setattr(runner, "update_bot_equity_state", Mock())
    status = Mock()
    monkeypatch.setattr(runner, "set_bot_status", status)
    monkeypatch.setattr(circuit_breaker, "check_circuit_breaker", lambda _: pause != "circuit")
    cap = Mock(side_effect=OSError) if pause == "cap_unreadable" else lambda _: pause not in {"daily", "already_daily"}
    monkeypatch.setattr(circuit_breaker, "check_llm_daily_cap", cap)
    monkeypatch.setattr("forven.bot_factory.memory.BotMemory", Mock())
    decide = AsyncMock(return_value=engine.DecisionResult(action_type="pass"))
    monkeypatch.setattr(engine, "run_decision_cycle", decide)
    monkeypatch.setattr(engine, "run_rule_cycle", decide)
    snapshot = {"pairs": {"ETH/USDT": {"current_price": 50}}}
    if pause != "missing_mark":
        snapshot["pairs"]["BTC/USDT"] = {"current_price": float("nan") if pause == "bad_mark" else 90.0}
    bot._fetch_market_snapshot = lambda: snapshot
    bot._in_session_hours = lambda: pause != "outside"
    bot._execute_close = Mock(return_value=(90, -10, 0, -30 if pause == "drawdown" else -10))

    async def stop(seconds: float = 0) -> None:
        assert seconds <= 60
        bot._shutdown = True

    monkeypatch.setattr(asyncio, "sleep", stop)
    monkeypatch.setattr(bot, "_sleep_until_utc_day_change", stop, raising=False)
    asyncio.run(bot._event_loop())
    decide.assert_not_awaited()
    if pause in {"missing_mark", "bad_mark"}:
        bot._execute_close.assert_not_called()
    else:
        bot._execute_close.assert_called_once()
        assert bot._execute_close.call_args.kwargs["reason"] == "stop_loss"
    if pause == "drawdown":
        assert status.call_args.args == ("B", "paused")
        assert "drawdown" in status.call_args.kwargs["error_message"]
    if pause in ("manual", "already_daily"):
        status.assert_not_called()


@pytest.mark.parametrize("outcome", ["paused", "error", "shutdown", "normal"])
def test_exiting_decision_task_drains_siblings_and_preserves_status(
    monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    bot = runner.BotRunner("B", parent_pid=1, run_id="abc")
    monkeypatch.setattr(runner, "get_bot_run_id", lambda _: "abc")
    monkeypatch.setattr(runner, "get_bot", lambda _: {"id": "B", "runtime_status": "running"})
    status = Mock()
    monkeypatch.setattr(runner, "set_bot_status", status)
    handlers = {}
    monkeypatch.setattr(signal, "signal", lambda signum, handler: handlers.update({signum: handler}))
    drained = []

    async def background() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            drained.append("stopped")

    async def finish() -> None:
        if outcome == "paused":
            bot._set_status("paused", error_message="Circuit breaker")
        elif outcome == "error":
            raise ValueError("bad config")
        elif outcome == "shutdown":
            handlers[getattr(signal, "SIGBREAK", signal.SIGTERM)](signal.SIGTERM, None)

    bot._heartbeat_loop = background
    bot._parent_check_loop = background
    bot._event_loop = finish

    async def exercise() -> None:
        await asyncio.wait_for(bot.run(), timeout=1)
        assert len(drained) == 2
        assert bot._shutdown

    asyncio.run(exercise())
    actual = [call.args[1] for call in status.call_args_list]
    assert actual == ([] if outcome == "shutdown" else ["stopped" if outcome == "normal" else outcome])


def test_overnight_session_is_anchored_to_its_opening_day() -> None:
    bot = runner.BotRunner("B", parent_pid=1)
    bot._config = {"session_hours": {"days": ["monday"], "timezone": "UTC", "start": "22:00", "end": "04:00"}}
    assert not bot._in_session_hours(datetime(2026, 10, 19, 1, tzinfo=timezone.utc))
    assert bot._in_session_hours(datetime(2026, 10, 19, 22, tzinfo=timezone.utc))
    assert bot._in_session_hours(datetime(2026, 10, 20, 1, tzinfo=timezone.utc))
    assert not bot._in_session_hours(datetime(2026, 10, 20, 4, tzinfo=timezone.utc))
    bot._config["session_hours"]["end"] = "27:00"
    assert not bot._in_session_hours(datetime(2026, 10, 19, 23, tzinfo=timezone.utc))


def test_signal_follower_can_exit_after_the_last_followed_pair_disappears(
    forven_db, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import data, db

    bot_id = db.create_bot({"name": "Follower", "bot_type": "signal", "rule_params": {"strategy_id": "S1"}})
    db.set_bot_run_id(bot_id, "abc")
    db.set_bot_status(bot_id, "running", pid=123)
    db.execute_bot_trade(bot_id=bot_id, ticker="BTC/USDT", direction="long", qty=1, price=100)
    bot = runner.BotRunner(bot_id, parent_pid=1, run_id="abc")
    bot._config = db.get_bot(bot_id)
    monkeypatch.setattr("forven.bot_factory.memory.BotMemory", Mock())
    monkeypatch.setattr(data, "load_parquet", Mock(return_value=None))
    monkeypatch.setattr(data, "fetch_ohlcv_chunked", Mock())
    bot._fetch_live_price = Mock(return_value=101.0)
    assert bot._get_pairs() == []

    async def stop(seconds: float) -> None:
        bot._shutdown = True

    monkeypatch.setattr(asyncio, "sleep", stop)
    asyncio.run(bot._event_loop())
    assert db.get_open_bot_positions(bot_id) == []
    assert db.get_bot_equity_state(bot_id)["realized_pnl"] == pytest.approx(1.0)
    snapshot = bot._fetch_market_snapshot()
    assert snapshot["pairs"]["BTC/USDT"]["exit_only"] is True
    allowed, _ = engine.check_risk_limits({"ticker": "BTC/USDT", "action": "BUY", "qty": 1}, bot._config, [], snapshot)
    assert not allowed
