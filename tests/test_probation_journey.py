"""Isolated paper-to-probation journey using measured fixture ledgers and the real gates.

Only the external liquidity feed and storage location are substituted. No order
submission or venue connection is needed for a lifecycle decision.
"""

from __future__ import annotations

import json
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from forven import breadth, db, live_liquidity, policy, probation, research_holdout
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.gauntlet.store import create_or_get_workflow
from forven.robustness.engine import holdout_settings, holdout_state
from forven.strategies import registry
from forven.strategies.execution_contract import capture_confirmation
from forven.util import params_fingerprint
from tests.gauntlet_artifact_fixtures import (
    bind_validation_steps, bound_walk_forward, insert_gauntlet_artifacts, passing_payloads,
    seed_venue_comparison,
)
from tests.test_promotion_execution_contract import _contract

pytestmark = [pytest.mark.dsr_gate_default, pytest.mark.gate_plan_defaults]


@pytest.fixture
def offline(forven_db: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from forven import api_core

    contacts: list[str] = []

    def forbidden(*_args: object, **_kwargs: object) -> None:
        contacts.append("unexpected network connection")
        raise AssertionError("Offline lifecycle fixture")

    for method in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, method, forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(live_liquidity, "_fetch_ctx", lambda asset: {"dayNtlVlm": "250000000"})
    monkeypatch.setattr(api_core, "_result_data_dirs", lambda: [str(tmp_path)])
    monkeypatch.setattr(api_core, "_ensure_result_data_dir", lambda: str(tmp_path))
    # Use normal builtin discovery. Patching an empty registry before the
    # first scan would delete this real builtin on fixture teardown while
    # leaving the process-wide discovery flag set for subsequent strategies.
    registry.discover(include_custom=False)
    assert registry.runtime_unloadable_reason("rsi_momentum", None) is None
    db.kv_set("forven:settings", {
        "research_settings": {"research_holdout": {
            "enabled": True, "established_at": "2025-01-01T00:00:00+00:00",
            "roll": "manual", "cutoff": "2025-06-01",
        }},
    })
    db.kv_set("daemon_state", {"account_equity": 50_000, "exchange_account": {"account_equity": 50_000}})
    seed_venue_comparison("ETH/USDT", "1h")
    return contacts


def _paper_candidate(sid: str, *, slow: bool, narrow_returns: bool = False) -> None:
    from forven.backtest_api import _write_backtest_result_artifacts

    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=35)).isoformat()
    rid = "confirm-" + sid
    returns = [.02, .01, -.004, .003, .015] * 10
    metrics = {"total_trades": len(returns), "backtest_months": 60 if slow else 4,
               "sharpe": 1.3, "profit_factor": 1.8, "avg_trade_pct": sum(returns) / len(returns)}
    cutoff = research_holdout.current_cutoff(holdout_settings())
    assert cutoff is not None
    start, end = (cutoff - timedelta(days=180)).isoformat(), (cutoff - timedelta(hours=1)).isoformat()
    cfg: dict[str, Any] = {"engine_version": BACKTEST_ENGINE_VERSION, "status": "succeeded"}
    # The paper and live fills below use one unit of exposure per unit of margin.
    contract = _contract(leverage=1.0)
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO strategies
               (id, name, type, runtime_type, symbol, timeframe, params, metrics, status, owner,
                stage, stage_changed_at, pinned_backtest_id, created_at, updated_at)
               VALUES (?, ?, 'rsi_momentum', 'rsi_momentum', 'ETH/USDT', '1h', '{}', ?, 'gauntlet',
                       'brain', 'gauntlet', ?, ?, ?, ?)""",
            (sid, sid, json.dumps(metrics), since, rid, since, since),
        )
        for result_id, kind, scores, meta in (
            (rid, "backtest", metrics, {**cfg, "params": {}, "whole_window": True, "execution_contract": contract}),
            ("search-" + sid, "optimization", {"n_trials": 100}, cfg),
            ("sealed-" + sid, "holdout", {"verdict": "PASS", "cutoff": cutoff.isoformat(),
                                          "out_of_sample": {"total_trades": 20, "total_return_pct": .063}},
             {**cfg, "params_hash": params_fingerprint({}), "request": {"strategy_id": sid, "cutoff": cutoff.isoformat()}}),
        ):
            conn.execute(
                """INSERT INTO backtest_results
                (result_id, strategy_id, result_type, symbol, timeframe, metrics_json, config_json, created_at)
                VALUES (?, ?, ?, 'ETH/USDT', '1h', ?, ?, ?)""",
                (result_id, sid, kind, json.dumps(scores), json.dumps(meta), since),
            )
        conn.execute("UPDATE backtest_results SET start_date=?, end_date=? WHERE result_id=?", (start, end, rid))
        measured, job = bound_walk_forward(
            {**passing_payloads()["walk_forward"], "baseline_hurdle": {"n_days": 180, "alpha_pct": 3.0}},
            contract=contract, baseline_result_id=rid, start=start, end=end,
        )
        insert_gauntlet_artifacts(conn, sid, symbol="ETH/USDT", created_at=since, overrides={"walk_forward": measured})
        conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id=?",
                     (json.dumps(job), f"{sid}-walk_forward"))

    trades = []
    for i, net in enumerate(returns):
        opened = cutoff - timedelta(days=(len(returns) - i) * (36 if slow else 2))
        trades.append({"entry_time": opened.isoformat(), "exit_time": (opened + timedelta(hours=3)).isoformat(),
                       "entry_price": 100, "exit_price": 100 * (1 + net), "direction": "long",
                       "size": 1, "pnl": 100 * net, "pnl_pct": net, "net_pnl_pct": net})
    _write_backtest_result_artifacts(rid, rid, trades, in_sample_trades=[])
    workflow = create_or_get_workflow(strategy_id=sid)
    with db.get_db() as conn:
        conn.execute("UPDATE gauntlet_steps SET status='passed' WHERE workflow_id=?", (workflow["id"],))
        conn.execute("UPDATE gauntlet_steps SET result_id=? WHERE workflow_id=? AND step_key='confirmation_backtest'",
                     (rid, workflow["id"]))
        bind_validation_steps(conn, workflow["id"])
        conn.execute("UPDATE gauntlet_workflows SET status='passed' WHERE id=?", (workflow["id"],))
        row = dict(conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone())
        validation = capture_confirmation(conn, row)
        assert validation["verified"], validation
        conn.execute("UPDATE strategies SET stage='paper', status='paper' WHERE id=?", (sid,))
        conn.execute("INSERT INTO strategy_events (strategy_id,from_state,to_state,details_json,created_at) "
                     "VALUES (?,'gauntlet','paper',?,?)",
                     (sid, json.dumps({"execution_validation": validation}), since))

    assets = breadth.BREADTH_ASSETS
    rows = [{"asset": asset, "trades": 35, "return_pct": 3.4, "sharpe": 1.1} for asset in assets]
    db.kv_set(breadth._state_key(sid), {
        "status": "done", "summary": breadth.summarize(rows, "ETH"), "rows": rows,
        "stamp": breadth._stamp(breadth.strategy_inputs(sid), assets),
    })
    assert holdout_state(sid)["state"] == "pass", holdout_state(sid)
    for i in range(2 if slow else 5):
        _trade(sid, i, live=False, narrow_returns=narrow_returns)


def _trade(sid: str, i: int, *, live: bool, loss: bool = False, narrow_returns: bool = False) -> None:
    net = .01 + i * .0001 if narrow_returns else (.012, .007, .011, .013, .006)[i % 5]
    if loss:
        net = -.25
    close = datetime.now(timezone.utc)
    opened = close if live else close - timedelta(days=i + 1)
    kind = "live" if live else "paper_challenger"
    signal = {"kernel_managed": True, "pnl_is_equity_fraction": not live, "validation_result_id": f"confirm-{sid}",
              "kernel_size_fraction": .04, "funding_complete": True, "funding_usd": 0.0}
    fee = .0006 if live else 0.0
    gross = net + fee
    price = 100 * (1 + gross)
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO trades (id, strategy, strategy_id, asset, direction, entry_price, exit_price, size,
               leverage, pnl_usd, pnl_pct, net_pnl_pct, status, execution_type, signal_data, opened_at, closed_at, timeframe,
               fill_entry_price, fill_exit_price, fees_pct)
               VALUES (?, ?, ?, 'ETH', 'long', 100, ?, 1, 1, ?, ?, ?, 'CLOSED', ?, ?, ?, ?, '1h',100,?,?)""",
            (f"{sid}-{kind}-{i}", sid, sid, price, gross * 100, gross, net, kind, json.dumps(signal),
             opened.isoformat(), close.isoformat(), price, fee),
        )


def test_conflicting_paper_leverage_holds_even_with_the_right_result_id(offline: list[str]) -> None:
    sid = "S-LEVERAGE"
    _paper_candidate(sid, slow=False)
    assert probation.entry_check(sid)["confirmation"]["matched"] == 5
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET leverage=2 WHERE strategy_id=?", (sid,))
    report = probation.entry_check(sid)
    assert not report["eligible"] and report["confirmation"]["matched"] == 0
    assert any(c.get("code") == "unresolved_paper_trades" for c in report["failing"])
    assert offline == []


@pytest.mark.parametrize("slow", [False, True])
def test_verified_paper_to_probation_graduation_and_demotion(offline: list[str], slow: bool) -> None:
    policy.save_pipeline_config({"robustness_thresholds": {"deflated_sharpe_gate_enabled": True}})
    probation.set_automation({"auto_demote": True}, actor="test")
    sid = "S-SLOW" if slow else "S-STANDARD"
    _paper_candidate(sid, slow=slow)
    report = probation.entry_check(sid)
    assert report["eligible"], json.dumps(report["failing"])
    assert report["slow"] is slow
    assert report["confirmation"]["matched"] == (2 if slow else 5)
    score = next(c for c in report["checks"] if c["key"] == "deflated_sharpe")
    assert score["current"] >= score["required"] == .9
    started = probation.start(sid, actor="api", confirm="PROBATION")
    assert started["in_probation"] and started["record"]["size_pct"] == 25
    assert started["record"]["bypassed"] == []
    assert probation.order_scale(sid)[0] == .25
    for i in range(5):
        _trade(sid, i, live=True)
    assert probation.set_size(sid, None, actor="api")["record"]["size_pct"] == 50
    with pytest.raises(probation.ProbationError, match="5 of 10"):
        probation.graduate(sid, actor="api", confirm="GO LIVE")
    for i in range(5, 10):
        _trade(sid, i, live=True)
    completed = probation.graduate(sid, actor="api", confirm="GO LIVE")
    assert not completed["in_probation"] and completed["record"]["state"] == "graduated"
    assert probation.order_scale(sid) == (1.0, None)
    _trade(sid, 10, live=True, loss=True)
    assert probation.tick()["demoting"] == [sid]
    assert probation.get_record(sid)["state"] == "active" and probation.order_scale(sid)[0] == .25
    _trade(sid, 11, live=True, loss=True)
    if slow:
        # The scanner still owns the exit. Simulate its eventual reconciled
        # close separately from the watchdog's decision to stop new entries.
        with db.get_db() as conn:
            conn.execute(
                "INSERT INTO trades (id, strategy_id, strategy, asset, direction, status, execution_type, "
                "entry_price, size, leverage, opened_at, timeframe) VALUES ('open', ?, ?, 'ETH', 'long', "
                "'OPEN', 'live', 100, 1, 1, ?, '1h')",
                (sid, sid, datetime.now(timezone.utc).isoformat()),
            )
    assert probation.tick()["demoting"] == [sid]
    if slow:
        assert probation.get_record(sid)["state"] == "demoting" and probation.order_scale(sid)[0] == 0
        with db.get_db() as conn:
            assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "live_graduated"
            assert conn.execute("SELECT status FROM trades WHERE id='open'").fetchone()[0] == "OPEN"
            conn.execute("UPDATE trades SET status='CLOSED', closed_at=?, exit_price=101, pnl_usd=1 WHERE id='open'",
                         (datetime.now(timezone.utc).isoformat(),))
        assert probation.tick()["demoted"] == [sid]
    assert probation.get_record(sid)["state"] == "demoted"
    assert probation.order_scale(sid)[0] == 0
    retry = probation.entry_check(sid)
    assert not retry["eligible"] and any(c["key"] == "cooldown" for c in retry["failing"])
    with db.get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "paper"
        assert conn.execute("SELECT count(*) FROM backtest_results WHERE result_type='holdout'").fetchone()[0] == 1
    assert not offline


def test_low_dsr_after_slow_confirmation_never_authorizes_new_entries(offline: list[str]) -> None:
    policy.save_pipeline_config({"robustness_thresholds": {"deflated_sharpe_gate_enabled": True}})
    sid = "S-LOW-DSR"
    _paper_candidate(sid, slow=True, narrow_returns=True)
    report = probation.entry_check(sid)
    assert report["slow"] and not report["eligible"]
    assert report["confirmation"]["matched"] == 2
    issue, = report["failing"]
    assert issue["key"] == "deflated_sharpe" and issue["current"] < issue["required"] == .9
    with pytest.raises(probation.ProbationError, match="Deflated Sharpe"):
        probation.start(sid, actor="api", confirm="PROBATION")
    assert not probation.get_record(sid) and probation.order_scale(sid)[0] == 0
    assert not offline


def test_a_qualified_candidate_cannot_duplicate_live_coin_risk(offline: list[str]) -> None:
    sid = "S-CONFLICT"
    _paper_candidate(sid, slow=False)
    assert probation.entry_check(sid)["eligible"]
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, type, symbol, timeframe, params, stage, status) "
            "VALUES ('S-OTHER', 'Another live strategy', 'ema_cross', 'ETH/USDT', '4h', ?, "
            "'live_graduated', 'live_graduated')", (json.dumps({"trade_mode": "long_only"}),),
        )
    with pytest.raises(probation.ProbationError, match="already trades ETH long live"):
        probation.start(sid, actor="api", confirm="PROBATION")
    assert not probation.get_record(sid) and probation.order_scale(sid)[0] == 0
    assert not offline


@pytest.mark.parametrize(("change", "code"), [
    ("grade", "robustness_failed"), ("unpriced", "robustness_missing"), ("dates", "robustness_missing"),
])
def test_paper_preview_and_both_start_paths_agree_without_touching_protected_evidence(
    offline: list[str], change: str, code: str,
) -> None:
    from fastapi import HTTPException

    from forven.routers import lifecycle
    from forven.routers import probation as routes

    sid = "S-REVIEW"
    _paper_candidate(sid, slow=False)
    initial = lifecycle.read_paper_live_readiness(sid)
    assert initial["ready"] and initial["target_stage"] == "probation"
    original = holdout_state(sid)
    with db.get_db() as conn:
        rid = f"{sid}-walk_forward"
        metrics = json.loads(conn.execute(
            "SELECT metrics_json FROM backtest_results WHERE result_id=?", (rid,),
        ).fetchone()[0])
        if change == "grade":
            metrics.update(verdict="FAIL", robust=False)
        elif change == "unpriced":
            metrics["splits"][1]["out_of_sample"]["funding_complete"] = False
        else:
            metrics["splits"][0]["date_range"]["train_end"] = metrics["splits"][0]["date_range"]["split_at"]
        conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id=?", (json.dumps(metrics), rid))
    preview = lifecycle.read_paper_live_readiness(sid)
    assert not preview["ready"] and preview["steps"][0]["reason_code"] == code
    entry = routes.read_strategy_probation(sid)["entry"]
    assert entry["eligible"] is False and entry["version"] is None
    assert [c["code"] for c in entry["failing"]] == [code]
    with pytest.raises(HTTPException) as refusal:
        routes.start_strategy_probation(sid, routes.ProbationStartBody(confirm="PROBATION", bypass=True))
    assert refusal.value.status_code == 400 and "Walk-forward" in refusal.value.detail["message"]
    probation.set_automation({"auto_entry": True}, actor="test", confirm="PROBATION")
    probation.tick()
    assert probation.get_record(sid) is None and probation.order_scale(sid)[0] == 0
    assert holdout_state(sid) == original
    with db.get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "paper"
        assert conn.execute("SELECT COUNT(*) FROM backtest_results WHERE result_type='holdout'").fetchone()[0] == 1
    assert not offline
