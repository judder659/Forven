"""Volume must be measured before admitting live exposure or demoting on thin markets."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
from unittest.mock import Mock

import pytest

from forven import brain, live_liquidity, pipeline_explain_cache, probation
from forven.db import get_db, kv_get, kv_set
from forven.exchange import liquidity
from forven.pipeline_explain import explain_pipeline
from tests.test_live_volume_availability import market as market
from tests.test_probation import _automation, _strategy, _trade, admission_env as admission_env, env as env


def _eligible_paper(sid: str = "S1") -> None:
    _strategy(sid)
    for _ in range(5):
        _trade(sid)


def test_offline_gate_is_pending_for_operator_watchdog_fleet_and_agent(
    env: dict, market: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from fastapi.testclient import TestClient

    from forven.agent import ForvenAgentClient, cli
    from forven.agents.tools_assistant import _tool_get_gate_report
    from forven.api import app
    from forven.mcp_server.server import build_server
    from tests.test_mcp_server import StubClient

    _eligible_paper()
    _eligible_paper("S2")
    fetch = Mock(return_value=None)
    monkeypatch.setattr(live_liquidity, "_fetch_ctx", fetch)
    draw = Mock(return_value=None)
    monkeypatch.setattr("forven.policy.holdout_gate_reason", draw)
    report = probation.entry_check("S1", submit_holdout=True)
    assert not report["eligible"] and not report["holdout_submitted"]
    [pending] = report["failing"]
    assert pending["ok"] is None and pending["key"] == "coin_volume"
    assert pending["code"] == "market_volume_unavailable" and pending["bypassable"] is False
    _automation(auto_entry=True)
    for actor in ("api", "probation"):
        with pytest.raises(probation.ProbationError, match="volume"):
            probation.start("S1", actor=actor, confirm="PROBATION", bypass=True)
    assert not env["transitions"]
    assert all(not call.kwargs["submit"] for call in draw.call_args_list)
    cards = explain_pipeline(stage="paper")["strategies"]
    assert len(cards) == 2
    for card in cards:
        assert card["evidence"]["probation"]["codes"]["coin_volume"] == "market_volume_unavailable"
        assert card["status"] == "waiting_evidence" and card["next_action"]["key"] == "retry"
        [volume] = [row for row in card["comparisons"] if row["metric"] == "coin_volume"]
        assert volume["current"] is volume["passed"] is None and volume["threshold"] == market["floor"]
    path = "/api/lifecycle/strategies/S1/gate-report"
    client = TestClient(app, raise_server_exceptions=False)
    try:
        response = client.get(path)
        assert response.status_code == 200
        data = response.json()
    finally:
        client.close()
    assert data["gate_reason_code"] == "market_volume_unavailable" and not data["agent_may_promote"]
    assert not data["failed_gates"] and not data["promotion_ready"] and "volume" in data["next_action"]["label"]
    transport = StubClient(responses={path: data})
    monkeypatch.setattr(ForvenAgentClient, "get", transport.get)
    assert cli.main(["gate-report", "S1"]) == 0
    assert json.loads(capsys.readouterr().out) == data
    _, mcp = asyncio.run(build_server(client=transport).call_tool("forven_get_gate_report", {"strategy_id": "S1"}))
    assert mcp == data
    assistant = json.loads(_tool_get_gate_report("S1"))
    for key in ("status", "gate_reason_code", "promotion_ready", "blockers", "failed_gates", "comparisons", "next_action"):
        assert assistant[key] == data[key]
    assert fetch.call_count == 1


def test_disabled_testnet_check_is_distinct_from_missing_mainnet_volume(
    env: dict, market: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _eligible_paper()
    monkeypatch.setattr(liquidity, "_load_settings", lambda: {"live_liquidity_guard_enabled": False})
    fetch = Mock(return_value=None)
    monkeypatch.setattr(live_liquidity, "_fetch_ctx", fetch)
    monkeypatch.setattr("forven.exchange.risk.orders_resolve_to_mainnet", lambda: False)
    assert probation.entry_check("S1")["eligible"]
    fetch.assert_not_called()
    monkeypatch.setattr("forven.exchange.risk.orders_resolve_to_mainnet", lambda: True)
    report = probation.entry_check("S1")
    assert not report["eligible"] and report["failing"][0]["code"] == "market_volume_unavailable"
    fetch.assert_called_once_with("BTC")


def test_old_snapshots_expire_and_market_recovers_without_waiting_for_the_watchdog(
    env: dict, market: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _eligible_paper()
    fake_now = probation._now()
    monkeypatch.setattr(probation, "_now", lambda: fake_now)
    fetch = Mock(return_value=None)
    monkeypatch.setattr(live_liquidity, "_fetch_ctx", fetch)
    before = {"checked_at": probation._iso(), "rules": probation._ready_rules(probation.knobs()), "format": 9,
              "strategies": [{"strategy_id": "S1", "eligible": True, "failing": []}]}
    kv_set(probation.READY_KV_KEY, before)
    assert not probation.current_ready_entries()
    cache = pipeline_explain_cache
    key = cache._key("paper", 200)
    cache._write_snapshot(key, {"at": fake_now.timestamp(), "payload": {"ok": True, "strategies": before["strategies"]}})
    path = cache._snapshot_path(key)
    stale = json.loads(path.read_text())
    path.write_text(json.dumps({**stale, "format": 2}))
    assert cache._read_snapshot(key) is None
    pending = probation.ready_cache()
    [entry] = pending["strategies"]
    assert not entry["eligible"] and entry["coin_volume"] == {"current": None, "required": market["floor"]}
    assert entry["failing"][0]["code"] == "market_volume_unavailable"
    assert probation.ready_cache() == pending
    assert probation.current_ready_entries() == [entry]
    assert fetch.call_count == 1
    fake_now += timedelta(seconds=live_liquidity.VOLUME_RETRY_SECONDS)
    market["now"] += live_liquidity.VOLUME_RETRY_SECONDS
    assert not probation.current_ready_entries()
    fetch.return_value = {"dayNtlVlm": "0"}
    [low] = probation.ready_cache()["strategies"]
    assert not low["eligible"] and low["coin_volume"] == {"current": 0, "required": market["floor"]}
    assert low["failing"][0]["code"] == "low_market_volume" and low["failing"][0]["ok"] is False
    [card] = explain_pipeline(stage="paper")["strategies"]
    [row] = [r for r in card["comparisons"] if r["metric"] == "coin_volume"]
    assert row["current"] == 0 and row["passed"] is False and row["threshold"] == market["floor"]
    assert card["status"] == "waiting_evidence" and card["blockers"][0]["code"] == "low_market_volume"
    assert fetch.call_count == 2
    assert env["transitions"] == []
    with get_db() as conn:
        assert conn.execute("SELECT count(*) FROM gate_rejections").fetchone()[0] == 0


@pytest.mark.parametrize(("key", "value"), [
    ("live_min_daily_volume_usd", 500_000_000), ("live_liquidity_guard_enabled", False), ("hyperliquid_testnet", False),
])
def test_market_rules_are_checked_again_in_the_admission_transaction(
    admission_env: dict, monkeypatch: pytest.MonkeyPatch, key: str, value: object,
) -> None:
    _automation(auto_entry=True)
    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", lambda *a: (True, "ok"))
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *a: None)
    _eligible_paper()
    kv_set("forven:settings", {
        "live_min_daily_volume_usd": 100_000, "live_liquidity_guard_enabled": True, "hyperliquid_testnet": True,
    })
    reviewed = probation.entry_check("S1")
    assert reviewed["eligible"] and reviewed["coin_volume"] == {"current": 250_000_000, "required": 100_000}
    assert probation.ready_cache()["strategies"][0]["eligible"]
    kv_set("forven:settings", {**kv_get("forven:settings", {}), key: value})
    assert not probation.current_ready_entries()
    context = {"version": reviewed["version"], "size": probation.knobs()["start_size_pct"], "bypassed": []}
    outcome = brain.transition_stage("S1", "live_graduated", actor="probation", probation_entry=True,
                                     probation_context=context)
    assert "evidence changed" in outcome["blocked_reason"].lower()
    assert probation.get_record("S1") is None
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id='S1'").fetchone()[0] == "paper"
