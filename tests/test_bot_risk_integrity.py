"""A decision can open exposure only with verifiable size and budget."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from forven.bot_factory import engine, rules, runner

CONFIG = {"id": "B", "capital_allocation": 1000, "max_position_pct": 10, "max_concurrent_positions": 1}
TRADE = {"ticker": "BTC/USDT", "action": "BUY", "qty": 1}
SNAPSHOT = {"pairs": {"BTC/USDT": {"current_price": 100}}}


@pytest.mark.parametrize(("key", "value"), [
    ("capital_allocation", False), ("capital_allocation", float("inf")),
    ("max_position_pct", float("nan")), ("max_position_pct", 101), ("max_position_pct", 0),
    ("max_concurrent_positions", 1.5), ("max_concurrent_positions", True),
    ("max_concurrent_positions", "none"), ("realized", -1000), ("realized", float("nan")),
    ("qty", True), ("qty", float("nan")), ("qty", "not a number"),
    ("ticker", ["BTC/USDT"]), ("price", True), ("price", float("nan")), ("price", "NaN"),
])
def test_invalid_inputs_deny_opens_but_never_stop_exits(key: str, value: object) -> None:
    trade = {**TRADE, key: value}
    cfg = {**CONFIG, key: value}
    market = {"pairs": {"BTC/USDT": {"current_price": cfg.get("price", 100)}}}
    for action in ("BUY", "SHORT", "SELL", "COVER"):
        checked, reason = engine.check_risk_limits(
            {**trade, "action": action}, cfg, [], market, realized_pnl=cfg.get("realized", 0),
        )
        if action in ("BUY", "SHORT"):
            assert checked is None and reason.startswith("Blocked:")
        else:
            assert checked["action"] == action


@pytest.mark.parametrize("key", ["size_pct", "qty"])
@pytest.mark.parametrize("invalid", [0, False, -1, "many", float("nan"), float("inf")])
def test_malformed_size_never_means_full_size(key: str, invalid: object) -> None:
    proposal = {"ticker": "BTC/USDT", "action": "BUY", key: invalid}
    accepted, _ = engine._size_and_check("BUY", proposal, CONFIG, [], SNAPSHOT, 0)
    assert accepted is None


def test_tight_stop_is_not_widened_or_rounded_to_zero() -> None:
    for stop in (0.00001, 0.00006, 0.01234):
        for requested in (None, 1):
            actual, _ = engine.clamp_exit_levels({"stop_loss_pct": requested}, {"stop_loss_pct": stop})
            assert actual == stop


def test_requested_close_never_retargets_a_different_lot() -> None:
    lots = [{**TRADE, "direction": "long", "trade_id": trade_id} for trade_id in ("first", "second")]
    for target in ("second", "gone"):
        trade = {**TRADE, "action": "SELL", "trade_id": target}
        accepted, _ = engine._size_and_check("SELL", trade, CONFIG, lots, SNAPSHOT, 0)
        if target == "gone":
            assert accepted is None
        else:
            assert accepted["trade_id"] == "second"


@pytest.mark.parametrize("invalid", [[], 1, {"approve": 1}, {"approve": ["no"]}, {"approve": {"answer": False}}])
def test_invalid_model_answers_veto_hybrid_open(monkeypatch: pytest.MonkeyPatch, invalid: object) -> None:
    for key in ("check_circuit_breaker", "check_llm_daily_cap", "record_llm_call", "record_success"):
        monkeypatch.setattr(engine, key, Mock(return_value=True))
    monkeypatch.setattr(engine, "ask_model", AsyncMock(return_value={
        "provider": "test", "model": "test", "response": json.dumps(invalid), "usage": {},
    }))
    accepted, reason, _ = asyncio.run(engine._ai_approves({**CONFIG, "model": "test"}, TRADE, SNAPSHOT, [], 0))
    assert not accepted and reason.startswith("Vetoed:")


def test_rule_cycle_reserves_open_slots_before_asking_for_another_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "log_bot_decision", Mock())
    approval = AsyncMock(return_value=(True, "Approved", {}))
    monkeypatch.setattr(engine, "_ai_approves", approval)
    cfg = {**CONFIG, "bot_type": "signal", "rule_params": {"ai_approval": True}}
    trades = [{**TRADE, "ticker": ticker, "follow": True} for ticker in ("BTC/USDT", "ETH/USDT")]
    snapshot = {"pairs": {t["ticker"]: {"current_price": 100} for t in trades}}
    positions: list[dict] = []
    decision = rules.RuleDecision("follow", trades)
    state = {}
    result = asyncio.run(engine.run_rule_cycle(cfg, decision, snapshot, positions, 0, state))
    assert positions == []
    assert result.trades() == [trades[0]]
    assert "maximum of 1 position" in result.reasoning
    approval.assert_awaited_once()
    next_decision = rules.RuleDecision("follow", [trades[1]])
    retry = asyncio.run(engine.run_rule_cycle(cfg, next_decision, snapshot, positions, 0, state))
    assert retry.trades() == [trades[1]]
    assert approval.await_count == 2


def test_unacknowledged_paper_trade_creates_no_phantom_lot(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = runner.BotRunner("B", parent_pid=1)
    bot._config = CONFIG
    monkeypatch.setattr(runner, "execute_bot_trade", Mock(return_value=None))
    position, refusal = bot._execute_open_routed(**TRADE, market_price=100, reasoning="rule")
    assert position is None and "paper" in refusal


def test_grid_bounds_precede_allocation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "range", Mock(side_effect=AssertionError("allocated invalid grid")), raising=False)
    for count, lower in ((10**12, 1), (2.1, 1), (2, -1)):
        params = {"pair": "BTC", "lower": lower, "upper": 100, "levels": count}
        assert rules.grid_levels(params) == ([], 0)
        assert rules.validate_grid(params)


def test_follow_start_compares_utc_instants_and_never_invents_a_side() -> None:
    followed = [
        {"asset": "BTC", "direction": "short", "opened_at": "2026-10-20 12:01:00"},
        {"asset": "ETH", "direction": "long", "opened_at": "2026-10-20T13:00:00+02:00"},
        {"asset": "SOL", "direction": "unknown", "opened_at": "2026-10-20T13:00:00Z"},
    ]
    market = {"pairs": {f"{coin}/USDT": {"current_price": 100} for coin in ("BTC", "ETH", "SOL")}}
    decision = rules.decide_signal(CONFIG, {}, market, [], followed, {"following_since": "2026-10-20T12:00:00"})
    assert [(t["ticker"], t["action"]) for t in decision.trades] == [("BTC/USDT", "SHORT")]


@pytest.mark.parametrize("size", [0.4, 101, 50])
def test_explicit_qty_cannot_override_a_smaller_or_invalid_size_request(size: float) -> None:
    accepted, _ = engine._size_and_check("BUY", {**TRADE, "size_pct": size}, CONFIG, [], SNAPSHOT, 0)
    assert accepted is None
