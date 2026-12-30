"""A workflow retry must use the same scored sample or stop for review."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NoReturn

import numpy as np
import pandas as pd
import pytest

from forven import api_core, data, data_manager
from forven.db import get_db, kv_set
from forven.gauntlet import engine, settings, store, tasks, worker
from forven.research_contract import research_read_cutoff
from forven.strategies import backtest, registry
from forven.strategies.builtin.rsi_momentum import RSIMomentumStrategy

pytestmark = [pytest.mark.gate_plan_defaults, pytest.mark.dsr_gate_default]
SYMBOL = "BTC/USDT"
HOUR = pd.Timedelta(hours=1)


@pytest.fixture
def candidate(forven_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    def unexpected(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("Pinned research must stay local and cannot promote this fixture")

    for name in ("socket.connect", "socket.sendto", "socket.connect_ex", "create_connection", "getaddrinfo"):
        monkeypatch.setattr(f"socket.{name}", unexpected)
    monkeypatch.setattr(data, "DATA_DIR", tmp_path / "ohlcv")
    monkeypatch.setenv("FORVEN_DATA_DIR", str(data.DATA_DIR))
    monkeypatch.setattr(data, "submit_ingestion", unexpected)
    monkeypatch.setattr(backtest, "_run_remote_backtest", unexpected)
    monkeypatch.setattr(backtest, "_sync_strategy_metrics_and_promote_if_eligible", unexpected)
    monkeypatch.setattr(data_manager.data_manager, "enrich", lambda df, *a, **kw: df)
    monkeypatch.setattr(backtest, "_enrich_with_market_data", lambda df, *a, **kw: df.assign(funding_rate=0.))
    registry.discover(include_custom=False)
    monkeypatch.setitem(registry._TYPE_MAP, "rsi_momentum", RSIMomentumStrategy)
    with get_db() as conn:
        conn.execute(
            """INSERT INTO strategies (id, name, symbol, timeframe, type, stage, status, params)
               VALUES ('pin', 'pin', ?, '1h', 'rsi_momentum', 'quick_screen', 'quick_screen', ?)""",
            (SYMBOL, json.dumps({"ema_fast": 3, "ema_slow": 6})),
        )
    return "pin"


def _series(count: int) -> pd.DataFrame:
    times = pd.date_range(end=pd.Timestamp(research_read_cutoff()) - HOUR, periods=count, freq="h")
    price = 100. + np.sin(np.arange(count) / 6.) * 4.
    return pd.DataFrame({
        "timestamp": times, "open": price, "high": price + 1., "low": price - 1.,
        "close": price + .1, "volume": 18.,
    })


def _stored(result_id: str) -> tuple[dict, dict]:
    with get_db() as conn:
        row = conn.execute(
            "SELECT config_json, metrics_json FROM backtest_results WHERE result_id=?", (result_id,),
        ).fetchone()
    return json.loads(row[0]), json.loads(row[1])


@pytest.mark.parametrize("offset", [0, 30, 59, 60])
def test_raw_read_keeps_opening_boundary_but_scoring_requires_completed_bars(candidate: str, offset: int) -> None:
    frame = _series(600)
    data.save_parquet(frame, SYMBOL, "1h")
    instant = frame.timestamp.iloc[500] + pd.Timedelta(minutes=offset)
    pin = instant.tz_convert("America/Moncton").isoformat()
    last_closed = 499 + int(offset == 60)
    raw = data.load_parquet(SYMBOL, "1h", as_of=pin)
    assert raw.timestamp.iloc[-1] == frame.timestamp.iloc[last_closed + 1]
    scored = backtest.load_backtest_candles("BTC", bars=240, timeframe="1h", as_of=pin)
    assert len(scored) == 240
    assert scored.index[-1] == frame.timestamp.iloc[last_closed]
    assert backtest._closed_at_pin(frame.set_index("timestamp"), "1h", pin).index[-1] == scored.index[-1]


@pytest.mark.parametrize(("timeframe", "close"), [
    ("15m", "2024-02-01 00:15"), ("4h", "2024-02-01 04:00"),
    ("1d", "2024-02-02"), ("1M", "2024-03-01"),
])
def test_first_eligible_instant_uses_the_actual_interval(timeframe: str, close: str) -> None:
    candle = pd.DataFrame({"timestamp": [pd.Timestamp("2024-02-01", tz="UTC")], "close": [2.]})
    instant = pd.Timestamp(close, tz="UTC")
    assert backtest._closed_at_pin(candle, timeframe, instant - pd.Timedelta(nanoseconds=1)).empty
    pd.testing.assert_frame_equal(backtest._closed_at_pin(candle, timeframe, instant), candle)


@pytest.mark.parametrize("configured", [True, False])
def test_submitted_pin_is_saved_and_unchanged_by_an_append(candidate: str, configured: bool) -> None:
    frame = _series(600)
    pin = (frame.timestamp.iloc[500] + HOUR / 2).isoformat()
    if configured:
        kv_set("forven:settings", {"data_engine_settings": {
            "point_in_time_mode": "as_of_pin", "point_in_time_as_of": pin,
        }})
    request = api_core.BacktestSubmitBody(
        strategy_id=candidate, symbol=SYMBOL, timeframe="1h", as_of=None if configured else pin,
        start=frame.timestamp.iloc[0].isoformat(), end=frame.timestamp.iloc[-1].isoformat(),
    )
    digests = set()
    for history in (frame.iloc[:500], frame):
        data.save_parquet(history, SYMBOL, "1h")
        response = api_core.post_backtest_submit(request, skip_auto_trash=True)
        assert response["status"] == "succeeded"
        config, metrics = _stored(response["result_id"])
        assert config["as_of"] == config["data_identity"]["as_of"] == pin
        assert pd.Timestamp(metrics["end_date"]) == frame.timestamp.iloc[499]
        digests.add(config["scored_input_sha256"])
    assert len(digests) == 1 and None not in digests


def test_chart_reconstruction_respects_the_scored_pin_and_market(candidate: str) -> None:
    series = _series(600)
    data.save_parquet(series.drop(index=480), SYMBOL, "1h")
    pin = datetime.now(timezone.utc).isoformat()
    data.save_parquet(series, SYMBOL, "1h")
    with get_db() as conn:
        conn.execute("UPDATE strategies SET symbol='ETH/USDT', timeframe='4h' WHERE id=?", (candidate,))
    chart = backtest.build_backtest_chart_context_from_result_detail({
        "strategy_id": candidate, "symbol": SYMBOL, "timeframe": "1h",
        "start": series.timestamp.iloc[450].isoformat(), "end": series.timestamp.iloc[-1].isoformat(),
        "config": {"as_of": pin, "strategy_type": "rsi_momentum"},
    })
    times = pd.to_datetime([bar["timestamp"] for bar in chart["bars"]], utc=True)
    assert series.timestamp.iloc[479] in times and series.timestamp.iloc[481] in times
    assert series.timestamp.iloc[480] not in times


def test_legacy_submit_never_forwards_a_local_pin_to_a_remote_engine(
    candidate: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import backtesting

    class Recorder:
        def run_backtest(self, **kwargs: object) -> NoReturn:
            pytest.fail("Remote execution would ignore this pin")

    monkeypatch.setattr(backtesting, "get_client", Recorder)
    series = _series(600)
    data.save_parquet(series, SYMBOL, "1h")
    pin = series.timestamp.iloc[500].isoformat()
    kv_set("forven:settings", {"remote_engine_enabled": True})
    run = api_core.post_backtesting_run({
        "strategy_id": candidate, "dataset_id": "BTC/USDT-1h", "as_of": pin, "bars": 600,
    })
    assert not run.get("error"), run
    assert pd.Timestamp(run["end_date"]) == series.timestamp.iloc[499]
    config, _ = _stored(run["result_id"])
    assert config["as_of"] == pin


def _recover(workflow: dict, attempt: dict) -> dict:
    stale = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    with get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET started_at=?, updated_at=? WHERE id=?", (stale, stale, attempt["id"]))
    assert engine.recover_stale_running_steps(stale_after_minutes=30)["blocked_runtime"] == 1
    assert engine.retry_step(attempt["id"])["status"] == "queued"
    retried = engine.claim_next_step(workflow["id"])
    assert retried["id"] == attempt["id"] and retried["attempt_count"] == attempt["attempt_count"] + 1
    return retried


@pytest.mark.parametrize("selected", [SYMBOL, "BTC"])
def test_scored_candles_and_dataset_identity_use_the_same_pair(candidate: str, selected: str) -> None:
    history = _series(24 * 120)
    if selected == SYMBOL:
        data.save_parquet(history, SYMBOL, "1h", source="pair")
    data.save_parquet(history.assign(close=history.close - .2), "BTC", "1h", source="bare")
    workflow = store.create_or_get_workflow(strategy_id=candidate, settings_snapshot=settings.build_settings_snapshot())
    attempt = engine.claim_next_step(workflow["id"])
    start, end = history.timestamp.iloc[300].isoformat(), history.timestamp.iloc[-1].isoformat()
    pin = tasks._workflow_as_of(workflow)
    request = api_core.BacktestSubmitBody(
        strategy_id=candidate, symbol=SYMBOL, timeframe="1h", as_of=pin, whole_window=True, start=start, end=end,
    )
    with worker.validation_attempt(attempt):
        response = api_core.post_backtest_submit(request, skip_auto_trash=True)
    config, report = _stored(response["result_id"])
    expected = backtest.load_backtest_candles(asset=SYMBOL, start_date=start, end_date=end, timeframe="1h", as_of=pin)
    assert expected.attrs["forven_candle_source"]["symbol"] == selected
    assert config["data_identity"]["checksum"] == data.compute_checksum(selected, "1h")
    assert report["data_source"] == config["data_identity"]["source"] == ("pair" if selected == SYMBOL else "bare")
    assert config["scored_input_sha256"] == backtest._per_bar_frame_signature(expected)


def test_legacy_confirmation_cannot_republish_a_shifted_window(candidate: str) -> None:
    history = _series(24 * 120)
    data.save_parquet(history, SYMBOL, "1h")
    workflow = store.create_or_get_workflow(strategy_id=candidate, settings_snapshot=settings.build_settings_snapshot())
    with get_db() as conn:
        conn.execute(
            """UPDATE gauntlet_steps SET status='passed' WHERE workflow_id=? AND order_index <
               (SELECT order_index FROM gauntlet_steps WHERE workflow_id=? AND step_key='confirmation_backtest')""",
            (workflow["id"], workflow["id"]),
        )
    attempt = engine.claim_next_step(workflow["id"])
    assert attempt["step_key"] == "confirmation_backtest"
    body = api_core.BacktestSubmitBody(
        strategy_id=candidate, symbol=SYMBOL, timeframe="1h", as_of=workflow["created_at"], whole_window=True,
        start=history.timestamp.iloc[300].isoformat(), end=history.timestamp.iloc[-1].isoformat(),
    )
    with worker.validation_attempt(attempt):
        first = api_core.post_backtest_submit(body, skip_auto_trash=True)
    with get_db() as conn:
        conn.execute(
            """UPDATE backtest_results SET config_json=json_remove(config_json, '$.pinned_request',
               '$.scored_input_sha256') WHERE result_id=?""", (first["result_id"],),
        )
    attempt = _recover(workflow, attempt)
    body.start = history.timestamp.iloc[350].isoformat()
    with worker.validation_attempt(attempt), pytest.raises(data.AsOfReconstructionError, match="window moved"):
        api_core.post_backtest_submit(body, skip_auto_trash=True)
    with get_db() as conn:
        assert conn.execute("SELECT count(*) FROM backtest_results WHERE strategy_id=?", (candidate,)).fetchone()[0] == 1


@pytest.mark.parametrize("change", ["legacy_pin", "legacy_score", "duration", "minute_history", "minute_missing"])
def test_recovery_cannot_replace_a_scored_sample_by_changing_request_or_exit_order(
    candidate: str, change: str,
) -> None:
    intrabar = change.startswith("minute")
    options = {"quick_screen_duration_days": 120, "kernel_intrabar_resolution": intrabar}
    kv_set("forven:settings", options)
    history = _series(24 * 1200)
    data.save_parquet(history, SYMBOL, "1h")
    snapshot = settings.build_settings_snapshot()
    if change.startswith("legacy"):
        del snapshot["workflow"]["gauntlet_as_of_pin"]
    elif change == "duration":
        # A deliberate fair-sample expansion is part of the original plan.
        snapshot["quick_screen"].update(min_trades=500, max_window_days=240)
    elif intrabar:
        params = {"ema_fast": 3, "ema_slow": 6, "execution_profile": {"stop_loss_pct": .5, "take_profit_pct": .5}}
        with get_db() as conn:
            conn.execute("UPDATE strategies SET params=? WHERE id=?", (json.dumps(params), candidate))
        # The first minute of every hour hits the target before the stop.
        data.save_parquet(history.assign(low=history.open), SYMBOL, "1m")

    workflow = store.create_or_get_workflow(strategy_id=candidate, settings_snapshot=snapshot)
    attempt = engine.claim_next_step(workflow["id"])
    with worker.validation_attempt(attempt):
        first = tasks.run_quick_screen(workflow, attempt)
    assert first["status"] == "passed", first
    config, report = _stored(first["result_id"])
    assert config["as_of"] == workflow["created_at"] and config["scored_input_sha256"]
    attempt = _recover(workflow, attempt)
    if change.startswith("legacy"):
        if change == "legacy_score":
            with get_db() as conn:
                conn.execute(
                    """UPDATE backtest_results SET config_json=json_remove(
                        config_json, '$.pinned_request', '$.scored_input_sha256') WHERE strategy_id=?""", (candidate,),
                )
        kv_set("forven:settings", {**options, "data_engine_settings": {"gauntlet_as_of_pin": False}})
    elif change == "duration":
        assert first["windows_tried"] == [120, 240]
        kv_set("forven:settings", {**options, "quick_screen_duration_days": 121})
    else:
        assert report["total_trades"] > 0 and report["total_return_pct"] > 0
        if change == "minute_history":
            data.save_parquet(history.iloc[:10], SYMBOL, "1m", allow_shrink=True)
        else:
            data.parquet_path(SYMBOL, "1m").unlink()
    with worker.validation_attempt(attempt):
        stopped = tasks.run_quick_screen(workflow, attempt)
    assert stopped["status"] == "blocked_operator" and stopped["reason_code"] == "pinned_inputs_changed", stopped
    assert stopped["merit"] is False and stopped["retryable"] is False
    with get_db() as conn:
        count = conn.execute("SELECT COUNT(*) FROM backtest_results WHERE strategy_id=?", (candidate,)).fetchone()[0]
    assert count == len(first["windows_tried"])

    if change == "minute_missing":
        engine.block_step(attempt["id"], stopped["status"], message=stopped["message"], payload=stopped)
        assert engine.requeue_retryable_blocked_steps() == 0
        assert engine.claim_next_step(workflow["id"]) is None
        with pytest.raises(ValueError, match="not retryable"):
            engine.retry_step(attempt["id"])
        with get_db() as conn:
            review = engine.operator_recovery(conn, candidate)
        assert review["action"] == "restart_screen" and review["reason_code"] == "pinned_inputs_changed"
        fresh = engine.retry_step(attempt["id"], actor="api", expected_updated_at=review["updated_at"])
        assert fresh["status"] == "pending" and fresh["attempt_count"] == 0 and fresh["result_id"] is None
        detail = store.get_workflow_detail(workflow["id"])
        reset = [event for event in detail["events"] if event["event_type"] == "workflow_reset"]
        assert len(reset) == 1 and json.loads(reset[0]["payload_json"])["previous_review"] == review
        new = detail["workflow"]
        assert new["created_at"] > workflow["created_at"]
        attempt = engine.claim_next_step(new["id"])
        with worker.validation_attempt(attempt):
            rerun = tasks.run_quick_screen(new, attempt)
        assert rerun["status"] == "passed" and rerun["result_id"] != first["result_id"], rerun
        latest, _ = _stored(rerun["result_id"])
        assert latest["as_of"] == new["created_at"] and latest["scored_input_sha256"] != config["scored_input_sha256"]
        assert _stored(first["result_id"]) == (config, report)
        with get_db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM backtest_results WHERE strategy_id=?", (candidate,)).fetchone()[0] == 2


@pytest.mark.parametrize("loss", ["enrichment", "legacy", "removed_bar"])
def test_interrupted_screen_keeps_its_inputs_or_stops_before_publication(
    candidate: str, monkeypatch: pytest.MonkeyPatch, loss: str,
) -> None:
    history = _series(24 * 2800)
    snapshot = settings.build_settings_snapshot()
    days = api_core.stage_backtest_duration_days("quick_screen")
    planned = tasks._plan_screen(
        {"created_at": datetime.now(timezone.utc).isoformat(), "settings_snapshot_json": json.dumps(snapshot)},
        SYMBOL, "1h", days,
    )
    window = planned.screen_window("1h", days)
    gap = history.timestamp == pd.Timestamp(window["end"]) - 50 * HOUR
    assert gap.sum() == 1
    data.save_parquet(history[~gap], SYMBOL, "1h")
    workflow = store.create_or_get_workflow(strategy_id=candidate, settings_snapshot=snapshot)
    attempt = engine.claim_next_step(workflow["id"])
    assert attempt["step_key"] == "quick_screen"
    with worker.validation_attempt(attempt):
        first = tasks.run_quick_screen(workflow, attempt)
    assert first["status"] == "passed", first
    old_config, old_report = _stored(first["result_id"])

    # Lose the step acknowledgement after persisting the first score.
    attempt = _recover(workflow, attempt)
    history.loc[gap, ["open", "high", "low", "close"]] = [106., 108., 104., 107.]
    data.save_parquet(history, SYMBOL, "1h")
    kv_set("forven:settings", {"data_engine_settings": {"gauntlet_as_of_pin": False}})
    assert settings.build_settings_snapshot()["workflow"]["gauntlet_as_of_pin"] is False
    assert tasks._workflow_as_of(workflow) == workflow["created_at"]
    with worker.validation_attempt(attempt):
        second = tasks.run_quick_screen(workflow, attempt)
    assert second["status"] == "passed", second
    new_config, new_report = _stored(second["result_id"])
    assert old_config["data_identity"]["checksum"] != new_config["data_identity"]["checksum"]
    assert first["research_calendar"] == second["research_calendar"] == planned.as_dict()
    for key in ("start", "end", "as_of", "scored_input_sha256"):
        assert old_config[key] == new_config[key] and old_config[key]
    for key in ("total_trades", "total_return_pct", "start_date", "end_date"):
        assert old_report[key] == new_report[key]

    # Lost history or an unverifiable prior measurement needs a reviewed new run.
    attempt = _recover(workflow, attempt)
    if loss == "enrichment":
        monkeypatch.setattr(data_manager.data_manager, "enrich", lambda df, *a, **kw: df.assign(ls_ratio=1.25))
    elif loss == "legacy":
        with get_db() as conn:
            conn.execute(
                """UPDATE backtest_results SET config_json=json_remove(
                    config_json, '$.pinned_request', '$.scored_input_sha256') WHERE strategy_id=?""", (candidate,),
            )
    else:
        data.save_parquet(history[~gap], SYMBOL, "1h", allow_shrink=True)
    with worker.validation_attempt(attempt):
        stopped = tasks.run_quick_screen(workflow, attempt)
    assert stopped["status"] == "blocked_operator" and stopped["reason_code"] == "pinned_inputs_changed"
    assert stopped["merit"] is False and stopped["retryable"] is False
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM backtest_results WHERE strategy_id=?", (candidate,)).fetchone()[0] == 2
