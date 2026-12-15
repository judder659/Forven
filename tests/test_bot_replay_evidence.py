"""Profitable editor trials or partial histories cannot arm the saved bot."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

from forven import db
from forven.api_domains import bot_factory as domain
from forven.bot_factory import live_gate
from forven.bot_factory import replay_service as service
from tests.test_bot_factory_replay import _config, _frame, _patched_frames


@pytest.fixture()
def recorded_bot(forven_db: Path) -> str:
    bot_id = db.create_bot({"name": "Testing", "model": "test-model", "stop_loss_pct": 2.0})
    _forward_record(bot_id)
    return bot_id


def _forward_record(bot_id: str) -> None:
    first = datetime.now(timezone.utc) - timedelta(days=40)
    with db.get_db() as conn:
        conn.executemany(
            """INSERT INTO trades
                (id, strategy, asset, direction, status, execution_type, source, opened_at, closed_at, pnl_usd)
               VALUES (?, 'test', 'BTC', 'long', 'CLOSED', 'paper', ?, ?, ?, 1.0)""",
            [(f"test-{i}", f"bot:{bot_id}", (first + timedelta(hours=i)).isoformat(),
              (first + timedelta(hours=i + 1)).isoformat()) for i in range(25)],
        )


def _record(bot_id: str, *, changes: dict | None = None, **summary: object) -> str:
    replay_id = db.create_bot_replay(
        bot_id=bot_id, config=service._replay_config(bot_id, changes),
        window_start="2026-01-01", window_end="2026-01-08",
    )
    db.finish_bot_replay(replay_id, result={"summary": {
        "pnl_usd": 15.0, "coverage_complete": True, "closed_trades": 2, **summary,
    }})
    return replay_id


def test_saved_settings_ignore_runtime_churn_and_require_the_latest_completed_run(recorded_bot: str) -> None:
    _record(recorded_bot)
    db.heartbeat_bot(recorded_bot)
    assert domain.api_live_gate(recorded_bot)["passed"]
    _record(recorded_bot, pnl_usd=-1)
    assert not domain.api_live_gate(recorded_bot)["passed"]


@pytest.mark.parametrize("changes", [
    {"bot_type": "grid", "rule_params": {"pair": "BTC", "lower": 100, "upper": 160, "levels": 3}},
    {"stop_loss_pct": 3.0}, {"strategy": "Different prompt"}, {"model": "different-model"},
    {"data_sources": ["regime"]}, {"max_position_pct": 85.0}, {"timeframe": "4h"},
])
def test_a_profitable_what_if_cannot_arm_the_saved_bot(recorded_bot: str, changes: dict) -> None:
    _record(recorded_bot, changes=changes)
    result = domain.api_live_gate(recorded_bot)
    assert not result["passed"]
    assert "settings" in live_gate.refusal(result)
    with pytest.raises(ValueError, match="live gate"):
        domain.api_go_live(recorded_bot, "GO LIVE", 500)
    assert db.get_bot(recorded_bot)["execution_mode"] == "paper"


@pytest.mark.parametrize("summary", [
    {"ended_early": "Stopped after 2 AI calls."},
    {"missing_pairs": ["ETH/USDT"]}, {"coverage_complete": False},
    {"inputs_not_replayed": ["strategy_signals"]}, {"closed_trades": 0},
])
def test_incomplete_replay_is_never_proof(recorded_bot: str, summary: dict) -> None:
    _record(recorded_bot, **summary)
    result = domain.api_live_gate(recorded_bot)
    assert not result["passed"]
    assert "replay" in live_gate.refusal(result).lower()


@pytest.mark.parametrize(("column", "value"), [
    ("created_at", "bad timestamp"), ("created_at", "2999-01-01"), ("config", None),
    ("summary", '[1]'), ("summary", '{"pnl_usd": 20}'),
    ("summary", '{"pnl_usd": "oops", "coverage_complete": true, "closed_trades": 2}'),
    ("summary", '{"pnl_usd": 1e999, "coverage_complete": true, "closed_trades": 2}'),
])
def test_historic_or_malformed_completion_cannot_bypass_the_gate(
    recorded_bot: str, column: str, value: str | None,
) -> None:
    replay_id = _record(recorded_bot)
    with db.get_db() as conn:
        conn.execute(f"UPDATE bot_replays SET {column} = ? WHERE id = ?", (value, replay_id))
    result = domain.api_live_gate(recorded_bot)
    assert not result["passed"]
    assert "replay" in live_gate.refusal(result).lower()


def test_accrued_funding_can_turn_apparent_profit_into_a_loss(recorded_bot: str) -> None:
    _record(recorded_bot)
    db.accrue_bot_funding(recorded_bot, 30.0)
    result = domain.api_live_gate(recorded_bot)
    assert not result["passed"]
    assert "funding" in live_gate.refusal(result).lower()


@pytest.mark.parametrize("pnl", [float("inf"), float("nan"), "not measured"])
def test_missing_or_invalid_profit_is_not_a_win(pnl: object) -> None:
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=42)
    ledger = [{"status": "CLOSED", "opened_at": old.isoformat(), "pnl_usd": pnl}] * 21
    result = live_gate.evaluate(ledger=ledger, replays=[], settings_changed_at=None, now=now)
    assert not next(c["ok"] for c in result["checks"] if c["key"] == "profit")


def _replay(frame: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp) -> dict:
    config = _config(bot_type="grid", timeframe="1h",
                     rule_params={"pair": "BTC", "lower": 90, "upper": 100, "levels": 5})
    with _patched_frames({"BTC/USDT": frame}):
        return asyncio.run(service.execute_replay(config, start, end))["summary"]


def test_warmup_candles_only_are_not_a_replay() -> None:
    frame = _frame([100.0] * 10)
    start = frame.index[-1] + pd.Timedelta(hours=1)
    with pytest.raises(ValueError, match="No stored.*Load"):
        _replay(frame, start, start + pd.Timedelta(days=1))


def test_replay_coverage_distinguishes_partial_days_from_partial_data() -> None:
    frame = _frame([100, 98, 96, 98, 100, 102, 100, 99])
    start = frame.index[0] + pd.Timedelta(minutes=30)
    end = frame.index[-1] + pd.Timedelta(minutes=30)
    complete = _replay(frame, start, end)
    assert complete["coverage_complete"] and not complete["coverage_warning"]
    assert complete["decisions"] == 6  # the last candle has not yet closed
    for missing in (1, 4, 6):
        partial = _replay(frame.drop(frame.index[missing]), start, end)
        assert not partial["coverage_complete"]
        assert "BTC/USDT" in partial["coverage_warning"]


@pytest.mark.parametrize("defect", [
    {"ended_early": "AI limit"}, {"missing_pairs": ["BTC/USDT"]}, {"coverage_complete": False},
    {"return_pct": float("inf")}, {"return_pct": "unknown"},
])
def test_partial_results_can_be_inspected_but_never_win_the_arena(defect: dict) -> None:
    rows = service.rank_arena([
        {"id": "partial", "status": "done", "summary": {"return_pct": 123, **defect}},
        {"id": "complete", "status": "done", "summary": {"return_pct": 4}},
    ])
    assert [(row["replay_id"], row["rank"]) for row in rows] == [("complete", 1), ("partial", None)]
    assert rows[-1]["unranked_reason"]


def test_a_failed_order_cannot_make_a_new_forward_record_look_older() -> None:
    now = datetime.now(timezone.utc)
    ledger = [
        {"status": "FAILED", "opened_at": (now - timedelta(days=60)).isoformat()},
        {"status": "CLOSED", "opened_at": (now - timedelta(days=2)).isoformat(), "pnl_usd": 2},
    ]
    result = live_gate.evaluate(ledger=ledger, replays=[], settings_changed_at=None, now=now)
    assert not next(c["ok"] for c in result["checks"] if c["key"] == "days")


def test_a_same_second_change_requires_a_new_replay(recorded_bot: str) -> None:
    _record(recorded_bot)
    db.update_bot(recorded_bot, {"strategy": "A new entry rule"})
    assert not domain.api_live_gate(recorded_bot)["passed"]
    _record(recorded_bot)
    assert domain.api_live_gate(recorded_bot)["passed"]


@pytest.mark.parametrize("marker", ["forced_test_signal", "paper_test_simulation", "simulation"])
def test_simulated_bot_entries_are_not_arming_evidence(recorded_bot: str, marker: str) -> None:
    _record(recorded_bot)
    assert domain.api_live_gate(recorded_bot)["passed"]
    with db.get_db() as conn:
        if marker == "simulation":
            conn.execute("UPDATE trades SET execution_type='simulation' WHERE source=?", (f"bot:{recorded_bot}",))
        else:
            conn.execute("UPDATE trades SET signal_data=json_object(?,1) WHERE source=?", (marker, f"bot:{recorded_bot}"))
    report = domain.api_live_gate(recorded_bot)
    assert not report["passed"]
    assert not next(check for check in report["checks"] if check["key"] == "trades")["ok"]
    with pytest.raises(ValueError, match="closed trades"):
        domain.api_go_live(recorded_bot, "GO LIVE", 500)
    assert len(db.get_bot_trades(recorded_bot)) == 25


@pytest.mark.parametrize("value", [True, "yes", "unknown"])
def test_paper_test_mode_blocks_arming_and_marks_new_paper_records(recorded_bot: str, value: object) -> None:
    _record(recorded_bot)
    db.kv_set("forven:settings", {"paper_test_mode_enabled": value})
    report = domain.api_live_gate(recorded_bot)
    assert not report["passed"] and "paper test" in live_gate.refusal(report).lower()
    with pytest.raises(ValueError, match="(?i)paper test"):
        domain.api_go_live(recorded_bot, "GO LIVE", 500)
    trade_id = db.execute_bot_trade(recorded_bot, "BTC", "long", .01, price=100)
    with db.get_db() as conn:
        row = conn.execute("SELECT signal_data FROM trades WHERE id=?", (trade_id,)).fetchone()
        assert json.loads(row["signal_data"])["paper_test_simulation"] is True


def test_mode_change_during_arming_refuses_live_and_releases_only_the_new_ceiling(
    recorded_bot: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.exchange import risk

    _record(recorded_bot)
    original = risk.set_live_notional_ceiling

    def enable_after_gate(*args: object, **kwargs: object) -> dict:
        recorded = original(*args, **kwargs)
        db.kv_set("forven:settings", {"paper_test_mode_enabled": True})
        return recorded

    monkeypatch.setattr(risk, "set_live_notional_ceiling", enable_after_gate)
    with pytest.raises(ValueError, match="(?i)paper test"):
        domain.api_go_live(recorded_bot, "GO LIVE", 500)
    assert db.get_bot(recorded_bot)["execution_mode"] == "paper"
    assert f"bot:{recorded_bot}" not in risk.get_live_notional_ceilings()


@pytest.mark.parametrize("bad_signal", ["[", "[]", "null"])
def test_unreadable_provenance_never_hides_an_unpriced_or_losing_trade(recorded_bot: str, bad_signal: str) -> None:
    _record(recorded_bot)
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=?, pnl_usd=-100 WHERE id='test-0'", (bad_signal,))
    report = domain.api_live_gate(recorded_bot)
    assert not report["passed"] and "reconcile" in live_gate.refusal(report).lower()
