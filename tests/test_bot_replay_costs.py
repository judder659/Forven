"""Replay costs, exact exits, slot reservations and archived evidence."""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from forven.bot_factory import performance
from forven.bot_factory import replay as rp
from forven.bot_factory import replay_service as rs
from forven.bot_factory.runner import _accrue_funding_cost
from tests.test_bot_factory_replay import _config, _frame, _patched_frames, _run


@pytest.mark.parametrize("action,direction,exit_action", [("BUY", "long", "SELL"), ("SHORT", "short", "COVER")])
@pytest.mark.parametrize("rate", [0.0, 10.0, -10.0])
def test_only_elapsed_funding_is_charged_once(
    action: str, direction: str, exit_action: str, rate: float,
) -> None:
    frame = _frame([100] * 5, freq="12h")
    seen = []

    async def decide(at, snapshot, positions, realized, state) -> rp.ReplayStep:
        seen.append(realized)
        if len(seen) in (1, 3):
            return rp.ReplayStep(trades=[{
                "action": action if len(seen) == 1 else exit_action, "ticker": "BTC/USDT", "qty": 2,
            }])
        return rp.ReplayStep()

    result = _run(_config(funding_rate_bps_per_day=rate), {"BTC/USDT": frame}, decide)
    [record] = result["trades"]
    summary = result["summary"]
    assert record["opened_at"] == frame.index[1].isoformat() and record["closed_at"] == frame.index[3].isoformat()
    paid = _accrue_funding_cost([record], 0, 86400, rate)
    expected = 2 * record["entry_price"] * rate / 10_000 * (1 if direction == "long" else -1)
    assert paid == pytest.approx(expected)
    assert seen[:2] == [0, 0] and seen[2] == pytest.approx(-paid / 2)
    assert record["funding_usd"] == summary["funding_usd"] == round(paid, 4)
    assert summary["funding_rate_bps_per_day"] == rate
    assert summary["pnl_usd"] == record["pnl_usd"] == round(-0.26 - paid, 4)
    assert result["curve"][-1]["equity"] == pytest.approx(1000 + record["pnl_usd"])


def test_funding_alone_can_activate_the_drawdown_pause() -> None:
    frame = _frame([100] * 5, freq="1D")

    async def decide(at, snapshot, positions, realized, state) -> rp.ReplayStep:
        return rp.ReplayStep(trades=[] if positions else [{"action": "BUY", "ticker": "BTC/USDT", "qty": 5}])

    config = _config(funding_rate_bps_per_day=300, max_drawdown_pct=1)
    result = _run(config, {"BTC/USDT": frame}, decide)
    assert "drawdown" in result["summary"]["ended_early"]
    assert result["trades"][0]["exit_reason"] == "drawdown limit"
    assert result["summary"]["funding_usd"] == pytest.approx(15.003)


@pytest.mark.parametrize("gap", [True, False])
def test_recheck_slots_and_prices_at_the_open_without_lookahead(gap: bool) -> None:
    frame = _frame([100, 120, 110, 105])
    if gap:
        frame.loc[frame.index[1], "open"] = 120
    config = _config(max_concurrent_positions=1)

    async def decide(at, snapshot, positions, realized, state) -> rp.ReplayStep:
        if at != frame.index[0]:
            return rp.ReplayStep()
        return rp.ReplayStep(trades=[{"action": "BUY", "ticker": "BTC/USDT", "qty": 5}] * 2)

    result = _run(config, {"BTC/USDT": frame}, decide, check=rs._risk_check(config))
    assert result["summary"]["refused"] == (2 if gap else 1)
    assert len(result["trades"]) == (0 if gap else 1)


@pytest.mark.parametrize("wrong", [{"trade_id": "old"}, {"ticker": "ETH"}, {"action": "COVER"}])
def test_an_explicit_exit_never_retargets_another_lot(wrong: dict) -> None:
    book = rp._Book(1000, 0.001, 0.001)
    when = _frame([100]).index[0].to_pydatetime()
    lot = book.open({"action": "BUY", "qty": 1, "ticker": "BTC"}, 100, when, {})
    request = {"action": "SELL", "ticker": "BTC", "trade_id": lot["trade_id"]}
    assert book.find(request) == lot
    assert book.find(request | wrong) is None


@pytest.mark.parametrize("join", [False, True])
def test_signal_followers_respect_join_policy_and_never_rank_omitted_approval(join: bool) -> None:
    frame = _frame([100, 100, 100, 110, 115])
    config = _config(bot_type="signal", rule_params={"strategy_id": "S1", "ai_approval": True, "join_open_trades": join})
    history = [{"asset": "BTC", "direction": "long", "opened_at": "2025-12-01T01:00:00+00:00", "closed_at": None}]
    with _patched_frames({"BTC/USDT": frame}), patch.object(rs, "_followed_history", return_value=history):
        result = asyncio.run(rs.execute_replay(config, frame.index[0], frame.index[-1] + rs._BAR["1h"]))
    assert bool(result["trades"]) == join
    assert result["summary"]["inputs_not_replayed"] == ["ai_approval"]
    assert "AI approval" in result["summary"]["note"]
    assert result["summary"]["ai_calls"] == 0
    [row] = rs.rank_arena([{"id": "R", "status": "done", "summary": result["summary"]}])
    assert row["rank"] is None and "AI approval" in row["unranked_reason"]


def test_older_runs_missing_funding_or_approval_are_unverified() -> None:
    measured = {"funding_rate_bps_per_day": 1.0, "funding_usd": 11.11}
    charged = {"funding_rate_bps_per_day": 1.0}
    assert not performance.incomplete_replay(measured, charged)
    assert "funding" in performance.incomplete_replay(measured, {"funding_rate_bps_per_day": -1})
    assert "funding" in performance.incomplete_replay({"funding_rate_bps_per_day": 1}, charged)
    assert "AI approval" in performance.incomplete_replay({}, {"bot_type": "signal", "rule_params": {"ai_approval": True}})


def test_unreadable_replay_attributes_are_ineligible() -> None:
    [row] = rs.rank_arena([{"id": "R", "status": "done", "config": "unknown", "summary": {"return_pct": 2}}])
    assert row["rank"] is None and "settings" in row["unranked_reason"]
    assert "inputs" in performance.incomplete_replay({"inputs_not_replayed": True})
