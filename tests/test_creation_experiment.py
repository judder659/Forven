"""Agent prototypes must isolate the proposed filter and never become admission evidence."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from forven import strategy_creation
from forven.agents.context import reset_tool_context, set_tool_context
from forven.agents.tools_backtesting import _tool_run_backtest
from forven.backtesting import BacktestingClient
from forven.creation_experiment import _leg, without_entry_filter
from forven.db import get_db
from forven.strategies import backtest, candidate_checks

TARGET, PEER = "BTC/USDT", "ETH/USDT"
START = pd.Timestamp("2023-01-01", tz="UTC")
STEP = pd.Timedelta(hours=4)
END = START + pd.Timedelta(days=300) - STEP
CREATED = "2026-12-17T13:00:00+00:00"
SPEC = {
    "entry_long": {"logic": "and", "conditions": [
        {"left": "close", "op": ">", "right": "open"},
        {"left": "volume", "op": ">", "right": 150},
    ]},
    "exit_long": {"logic": "or", "conditions": [{"left": "close", "op": "<=", "right": "open"}]},
}
PROBE = {"asset": TARGET, "strategy_type": "rule_engine", "timeframe": "4h",
         "params": {"spec": SPEC}, "compare_entry_filter": True}


def _candles(market: str, **kwargs: object) -> pd.DataFrame:
    assert kwargs["offline_example"] is True and kwargs["timeframe"] == "4h"
    assert pd.Timestamp(kwargs["start_date"]) == START and pd.Timestamp(kwargs["end_date"]) == END
    assert kwargs["as_of"] == CREATED and kwargs["warmup_bars"] == 210
    idx = pd.date_range(START - 210 * STEP, END, freq=STEP)
    prices = pd.DataFrame({
        "open": 100., "high": 100.25, "low": 99.75, "close": 100., "volume": 100., "funding_rate": 0.,
    }, index=idx)
    # Both sides see the same price moves. Only high volume identifies
    # subsequent gains, and the pattern is reversed on the comparison market.
    active = idx[220:-4:12]
    high_volume = np.arange(len(active)) % 2 == 0
    gains = (high_volume == (market == TARGET))
    prices.loc[active, "close"] = 100.2
    prices.loc[active[high_volume], "volume"] = 200.
    prices.loc[active[gains] + 2 * STEP, ["open", "high", "close"]] = [101., 101.2, 101.]
    prices.loc[active[~gains] + 2 * STEP, ["open", "low", "close"]] = [99., 98.8, 99.]
    prices.attrs["forven_candle_source"] = {"symbol": market}
    return prices


@pytest.fixture
def internal(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    payload = {
        "origin_mode": strategy_creation.AUTONOMOUS_ORIGIN, "target_symbol": TARGET,
        "discovery": {"kind": "explore", "version": 1, "mechanism_id": "risk_transfer", "comparison_market": PEER},
    }
    with get_db() as conn:
        conn.execute(
            """INSERT INTO agent_tasks (display_id,type,status,created_at,agent_id,input_data,source)
               VALUES ('T307','generate_strategies','running',?,'strategy-developer',?,'system')""",
            (CREATED, json.dumps(payload)),
        )
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {
        "backtest_fee_bps": 6., "backtest_slippage_bps": 1.25, "default_leverage": 1.,
    })
    monkeypatch.setattr(candidate_checks, "candidate_window", lambda market, tf, created_at: {
        "start_date": (START - STEP if market == TARGET else START).isoformat(),
        "end_date": (END + STEP if market == PEER else END).isoformat(),
    })
    monkeypatch.setattr(backtest, "load_backtest_candles", _candles)
    tokens = set_tool_context("strategy-developer", "T307", tools_context="develop")
    try:
        strategy_creation.declare_discovery_idea("T307", {
            "title": "Activity controls for a directional move",
            "market_thesis": "High activity identifies directional continuation.",
            "mechanism": "Buy on a green candle with high volume. Compare green candles alone.",
            "disproof": "No improvement over the control after costs.",
            "target_assets": [TARGET], "target_timeframes": ["4h"], "source_type": "test",
        })
        yield
    finally:
        reset_tool_context(tokens)


def test_agent_prototype_exposes_disconfirming_peer_and_no_gate_evidence(
    internal: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    submitted = []
    run = backtest.backtest_strategy

    def capture(**kwargs: object) -> dict:
        submitted.append(kwargs)
        assert not kwargs["sync_strategy_state"] and not kwargs["persist_legacy_run"] and not kwargs["regime_gate"]
        assert kwargs["offline_example"] and kwargs["leverage"] == 1.
        assert kwargs["candles_df"].index[-1] == END
        return run(**kwargs)

    monkeypatch.setattr(backtest, "backtest_strategy", capture)
    proposed = deepcopy(PROBE)
    raw = _tool_run_backtest(proposed)
    assert raw.startswith("{"), raw
    result = json.loads(raw)
    assert proposed == PROBE and result["scope"] == "selection_only"
    assert len(submitted) == 8 and {(kw["fee_bps"], kw["slippage_bps"]) for kw in submitted} == {(6., 1.25), (12., 2.5)}
    for market, direction in [(TARGET, 1.), (PEER, -1.)]:
        study = result["markets"][market]
        assert "unavailable" not in study, study
        assert study["normal"]["proposed"]["later_vs_market_and_trend"]["n_days"] >= 60
        for period in ("early", "later"):
            for case in ("normal", "double_cost"):
                assert study[case]["difference_percentage_points"][period] * direction > 0
                assert study[case]["proposed"][period]["trades"] < study[case]["control"][period]["trades"]
            assert study["normal"]["proposed"][period]["net_pct"] > study["double_cost"]["proposed"][period]["net_pct"]
    assert strategy_creation.discovery_provenance("T307")["preview_trials"] == 2
    assert strategy_creation.observed_selection_end("T307") == END + STEP
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM backtest_results WHERE strategy_id='entry-filter-preview'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM strategies WHERE id='entry-filter-preview'").fetchone()[0] == 0


def test_removes_exactly_one_filter_from_each_side() -> None:
    both = deepcopy(SPEC)
    both["entry_short"] = deepcopy(SPEC["entry_long"])
    control, mode = without_entry_filter(both)
    assert mode == "both"
    assert control["exit_long"] == both["exit_long"]
    for key in ("entry_long", "entry_short"):
        assert len(both[key]["conditions"]) == 2
        assert control[key]["conditions"] == both[key]["conditions"][:-1]
    with pytest.raises(ValueError, match="AND"):
        without_entry_filter({"entry_long": {**SPEC["entry_long"], "logic": "or"}})
    with pytest.raises(ValueError, match="AND"):
        without_entry_filter(control)


@pytest.mark.parametrize("bad", [
    {"asset": PEER}, {"strategy_type": "ema_cross"}, {"params": {"spec": SPEC, "leverage": 4}},
    {"params": {"assigned_probe": True}}, {"params": {"assigned_probe": True, "spec": SPEC}},
    {"bars": 200}, {"end_date": "2030-01-01"}, {"as_of": "2030-01-01"},
])
def test_tool_rejects_overrides_before_reading(
    internal: None, bad: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda *a, **kw: pytest.fail("unexpected read"))
    assert _tool_run_backtest({**PROBE, **bad}).startswith("Backtest error:")
    assert not strategy_creation.discovery_provenance("T307")
    assert "comparison only" in strategy_creation.paired_registration_error("T307", PEER)


def test_no_unassigned_read_and_missing_history_is_explicit(internal: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(market: str, **kwargs: object) -> pd.DataFrame:
        frame = _candles(market, **kwargs)
        if market == PEER:
            frame.attrs["forven_candle_source"]["symbol"] = TARGET
        else:
            frame.loc[START, "funding_rate"] = np.nan
        return frame

    monkeypatch.setattr(backtest, "load_backtest_candles", missing)
    report = json.loads(_tool_run_backtest(deepcopy(PROBE)))
    assert all("unavailable" in x for x in report["markets"].values())
    assert not strategy_creation.discovery_provenance("T307")
    with get_db() as conn:
        conn.execute("UPDATE agent_tasks SET status='completed' WHERE display_id='T307'")
    assert _tool_run_backtest(deepcopy(PROBE)).startswith("Backtest error:")


def test_late_funding_can_price_a_hold_but_cannot_supply_an_opening_signal(
    internal: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.strategies.funding import align_funding

    def settled(market: str, **kwargs: object) -> pd.DataFrame:
        frame = _candles(market, **kwargs)
        # A small publication delay preserves coverage, a real outage does not.
        prints = frame.index.where(frame.index != START, START + pd.Timedelta(
            milliseconds=1 if market == TARGET else 60_000,
        ))
        funding = align_funding(frame.index, pd.Series(.000001, index=prints), pd.Timedelta(hours=8))
        assert pd.isna(funding.loc[START, "funding_rate"])
        frame[funding.columns] = funding
        return frame

    monkeypatch.setattr(backtest, "load_backtest_candles", settled)
    result = json.loads(_tool_run_backtest(deepcopy(PROBE)))
    assert result["markets"][TARGET]["normal"]["proposed"]["early"]["trades"] > 0
    assert "incomplete" in result["markets"][PEER]["unavailable"]
    needs_signal = deepcopy(PROBE)
    needs_signal["params"]["spec"]["entry_long"]["conditions"][-1]["left"] = "funding_rate"
    compared = json.loads(_tool_run_backtest(needs_signal))
    assert all("incomplete" in x["unavailable"] for x in compared["markets"].values())


def test_no_trades_or_incomplete_trades_cannot_claim_net_returns() -> None:
    assert _leg({"total_trades": 0}, []) == {"trades": 0, "net_pct": None}
    with pytest.raises(ValueError, match="Funding"):
        _leg({"total_trades": 1, "total_return_pct": .5}, [{}])


@pytest.mark.parametrize(("column", "value"), [
    ("open", 1000.), ("close", 0.5), ("low", 0.), ("high", 98.), ("volume", -1.),
])
def test_invalid_candle_cannot_be_used_as_a_profitable_exit(
    internal: None, monkeypatch: pytest.MonkeyPatch, column: str, value: float,
) -> None:
    def broken(market: str, **kwargs: object) -> pd.DataFrame:
        frame = _candles(market, **kwargs)
        exit_bar = frame.index[frame.volume == 200][-2] + 2 * STEP
        frame.loc[exit_bar, column] = value
        return frame

    monkeypatch.setattr(backtest, "load_backtest_candles", broken)
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kw: pytest.fail("invalid candle reached kernel"))
    report = json.loads(_tool_run_backtest(deepcopy(PROBE)))
    assert all("Invalid OHLC" in result["unavailable"] for result in report["markets"].values())
    assert not strategy_creation.discovery_provenance("T307")


def test_comparison_market_cannot_become_primary_and_new_trials_accumulate(
    internal: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agents import tools_backtesting, tools_brain

    def compare(spec: dict, *, target: str, peer: str, timeframe: str, created: str, assigned: dict | None) -> dict:
        assert (target, peer) == (TARGET, PEER)
        assert assigned is None
        return {"markets": {target: {"normal": {}}, peer: {"normal": {}}},
                "start": START.isoformat(), "last_open": END.isoformat()}

    monkeypatch.setattr(candidate_checks, "compare_entry_filter", compare)
    assert "comparison only" in strategy_creation.paired_registration_error("T307", PEER)
    changed = deepcopy(PROBE)
    changed["params"]["spec"]["entry_long"]["conditions"][-1]["right"] = 140
    for request in (PROBE, PROBE, changed, {**PROBE, "timeframe": "1h"}):
        assert "markets" in json.loads(_tool_run_backtest(request))
    assert strategy_creation.discovery_provenance("T307")["preview_trials"] == 6
    assert strategy_creation.observed_selection_end("T307") == END + STEP
    for market in ("BTC", "BTC-USDT", "BTC/USDT:USDT"):
        assert strategy_creation.paired_registration_error("T307", market) is None
    for market in (PEER, "ETHUSDT", "SOL", "BTC/USDC", ""):
        assert "comparison only" in strategy_creation.paired_registration_error("T307", market)
    monkeypatch.setattr("forven.backtesting.get_client", lambda: object())
    monkeypatch.setattr(tools_backtesting, "_check_backtesting_available", lambda: True)
    assert "comparison only" in tools_backtesting._tool_backtesting("forven_create_strategy", {"symbol": PEER})
    assert "comparison only" in tools_brain._tool_create_strategy({"symbol": PEER})
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM strategies").fetchone()
        conn.execute("UPDATE agent_tasks SET input_data=json_set(input_data,'$.target_symbol','SOL/USDT')")
    assert not strategy_creation.assignment_markets("T307")
    assert "changed" in strategy_creation.paired_registration_error("T307", "SOL")
    with get_db() as conn:
        conn.execute("UPDATE agent_tasks SET input_data=NULL WHERE display_id='T307'")
    assert "changed" in strategy_creation.paired_registration_error("T307", PEER)
    assert "changed" in tools_brain._tool_create_strategy({"symbol": PEER})


def test_failed_preview_does_not_advise_switching_to_the_control(
    internal: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agents.tools_backtesting import _candidate_trade_gate

    assert strategy_creation.record_preview(kind="entry_filter", request={"target": TARGET, "peer": PEER}, trials=2)
    monkeypatch.setattr(candidate_checks, "check_candidate_trades", lambda *a, **kw: candidate_checks.CandidateTradeCheck(
        "ok", trades=50, min_trades=30, symbol=TARGET, timeframe="4h", screen_failures=("loss",),
    ))
    for reason in (None, "untestable:dead_market"):
        note = _candidate_trade_gate("S81", started_at=time.monotonic(), untestable_reason=reason)
        assert "comparison only" in note and TARGET in note
        assert "another market" not in note and "move it" not in note


@pytest.fixture
def local_client(internal: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[BacktestingClient]:
    from forven.agents import tools_backtesting as tools

    monkeypatch.setenv("FORVEN_API_KEY", "test-api")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "test-operator")
    monkeypatch.setattr("forven.gauntlet.settings.build_settings_snapshot", lambda: {})
    client = BacktestingClient(base_url="http://127.0.0.1:8003/api")
    monkeypatch.setattr(client._client, "post", lambda *a, **kw: pytest.fail("unexpected external registration"))
    monkeypatch.setattr("forven.backtesting.get_client", lambda: client)
    monkeypatch.setattr(tools, "_check_backtesting_available", lambda: True)
    try:
        yield client
    finally:
        client.close()


def test_creator_is_linked_before_workflow_even_if_the_response_is_lost(
    local_client: BacktestingClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agents import tools_backtesting as tools

    with get_db() as conn:
        conn.execute(
            """INSERT INTO agents (id, name, role, model, model_id)
               VALUES ('strategy-developer', 'Developer', 'strategy-developer', 'test', 'test-model')""",
        )
    seen = []

    def start(*, strategy_id: str, **kwargs: object) -> dict:
        with get_db() as conn:
            seen.append(tuple(conn.execute(
                """SELECT s.origin_task_id, s.origin_agent_id, s.origin_model, t.strategy_id=s.id
                   FROM strategies s JOIN agent_tasks t ON t.display_id=s.origin_task_id WHERE s.id=?""",
                (strategy_id,),
            ).fetchone()))
        return {"id": 11}

    def interrupted(*args: object) -> None:
        raise RuntimeError("response interrupted")

    monkeypatch.setattr("forven.gauntlet.store.create_or_get_workflow", start)
    monkeypatch.setattr(tools, "_persist_strategy_provenance", interrupted)
    reply = tools._tool_backtesting("forven_create_strategy", {
        "name": "EMA", "strategy_type": "ema_cross", "symbol": TARGET, "timeframe": "4h",
        "params": {}, "hypothesis_id": strategy_creation.discovery_plan("T307").hypothesis_id,
        "origin_task_id": "T999", "origin_agent_id": "brain",
    })
    assert "response interrupted" in reply, reply
    assert seen == [("T307", "strategy-developer", "test-model", 1)]


@pytest.mark.parametrize("reason", ["wrong_market", "closed", "api", "operator", "remote"])
def test_unauthorized_creation_cannot_leave_a_container(local_client: BacktestingClient, reason: str) -> None:
    from fastapi import HTTPException
    from tests.test_agent_parent_strategy_lineage import _hypothesis

    assert strategy_creation.record_preview(kind="entry_filter", request={"target": TARGET, "peer": PEER}, trials=2)
    if reason == "closed":
        with get_db() as conn:
            conn.execute("UPDATE agent_tasks SET status='done' WHERE display_id='T307'")
    elif reason in ("api", "operator"):
        del local_client._client.headers[f"x-{reason}-key"]
    elif reason == "remote":
        local_client.base_url = "https://example.invalid/api"
    with pytest.raises((HTTPException, ValueError)) as error:
        local_client.create_strategy(
            name="EMA", type="ema_cross", symbol=PEER if reason == "wrong_market" else TARGET,
            params={}, hypothesis_id=_hypothesis("ema"),
        )
    if reason == "remote":
        assert "register_strategy" in str(error.value)
    else:
        assert error.value.status_code == (401 if reason in ("api", "operator") else 409)
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM strategies").fetchone()
        assert not conn.execute("SELECT 1 FROM gauntlet_workflows").fetchone()


def test_http_caller_cannot_supply_worker_identity(local_client: BacktestingClient) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from forven.routers.backtesting import router
    from tests.test_agent_parent_strategy_lineage import _hypothesis

    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers={"x-api-key": "test-api", "x-operator-key": "test-operator"}) as api:
        reply = api.post("/api/backtesting/strategies", json={
            "name": "EMA", "type": "ema_cross", "symbol": TARGET, "hypothesis_id": _hypothesis("manual"),
            "params": {}, "worker_task": ["strategy-developer", "T307"], "origin_task_id": "T307",
            "origin_agent_id": "strategy-developer", "origin_model": "forged",
        })
    assert reply.status_code == 200, reply.text
    with get_db() as conn:
        assert tuple(conn.execute(
            "SELECT origin_task_id, origin_agent_id, origin_model FROM strategies WHERE id=?",
            (reply.json()["strategy_id"],),
        ).fetchone()) == (None, None, None)
        assert conn.execute("SELECT strategy_id FROM agent_tasks WHERE display_id='T307'").fetchone()[0] is None


@pytest.mark.parametrize("preview", [True, False])
def test_assignment_survives_ordinary_previews_and_a_losing_registration(
    local_client: BacktestingClient, monkeypatch: pytest.MonkeyPatch, preview: bool,
) -> None:
    from fastapi import HTTPException

    from forven.agents import tools_backtesting as tools
    from tests.test_agent_parent_strategy_lineage import _hypothesis

    # Reverse the synthetic returns. The ordinary preview favors the peer.
    def load(asset: str, **kw: object) -> pd.DataFrame:
        market = PEER if asset == TARGET else TARGET
        frame = _candles(market, offline_example=True, timeframe="4h", start_date=START,
                         end_date=END, as_of=CREATED, warmup_bars=210)
        frame.attrs["forven_candle_source"]["symbol"] = asset
        return frame

    monkeypatch.setattr(backtest, "load_backtest_candles", load)
    monkeypatch.setattr(backtest, "_should_use_process_isolation", lambda: False)
    monkeypatch.setattr(candidate_checks, "candidate_window", lambda *a, **kw: {
        "start_date": START.isoformat(), "end_date": END.isoformat(),
    })
    monkeypatch.setattr("forven.gauntlet.store.create_or_get_workflow", lambda **kw: {"id": 11})
    if preview:
        for symbol, sign in ((TARGET, "-"), (PEER, "+")):
            report = json.loads(_tool_run_backtest({
                "asset": symbol, "strategy_type": "rule_engine", "timeframe": "4h", "params": {"spec": SPEC},
            }))
            assert f"return {sign}" in report["quick_screen_preview"]
        assert strategy_creation.discovery_provenance("T307")["preview_trials"] == 2

    declared = strategy_creation.discovery_plan("T307").hypothesis_id
    later = _hypothesis("Replacement after seeing the results")
    create = {"name": "Volume", "strategy_type": "rule_engine", "symbol": TARGET, "timeframe": "4h",
              "params": {"spec": SPEC}, "hypothesis_id": declared}
    assert "comparison only" in tools._tool_backtesting("forven_create_strategy", {**create, "symbol": PEER})
    assert "predeclared" in tools._tool_backtesting("forven_create_strategy", {**create, "hypothesis_id": later})
    with pytest.raises(HTTPException, match="predeclared"):
        local_client.create_strategy(name="EMA", type="ema_cross", symbol=TARGET, params={}, hypothesis_id=later)
    candidate = json.loads(tools._tool_backtesting("forven_create_strategy", create))
    assert candidate["ok"] and "return -" in candidate["trade_check"]
    assert "Revise the idea" not in candidate["trade_check"]
    assert strategy_creation.discovery_provenance("T307")["preview_trials"] == (2 if preview else 1)
    other = deepcopy(create)
    other["params"]["spec"]["entry_long"]["conditions"][-1]["op"] = "<"
    assert "already registered" in tools._tool_backtesting("forven_create_strategy", other)
    with pytest.raises(HTTPException, match="already registered"):
        local_client.create_strategy(name="EMA", type="ema_cross", symbol=TARGET, params={}, hypothesis_id=declared)
    assert "already registered" in tools._tool_register_strategy({
        "code": "raise AssertionError()", "type_name": "second_try", "hypothesis_id": declared,
    })
    with get_db() as conn:
        assert [tuple(r) for r in conn.execute("SELECT symbol, hypothesis_id, origin_task_id FROM strategies")] == [
            (TARGET, declared, "T307"),
        ]
        assert not conn.execute("SELECT 1 FROM backtest_results").fetchone()


def test_original_rule_keeps_its_market_interval_and_proposed_filter(
    local_client: BacktestingClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    monkeypatch.setattr("forven.gauntlet.store.create_or_get_workflow", lambda **kw: {"id": 11})
    result = json.loads(_tool_run_backtest(deepcopy(PROBE)))
    assert "normal" in result["markets"][TARGET]
    # A later sensitivity check uses the proposed rule as its own control.
    # The first proposal must still be eligible.
    sensitivity = deepcopy(PROBE)
    sensitivity["params"]["spec"]["entry_long"]["conditions"].append(
        {"left": "close", "op": ">", "right": 50},
    )
    assert "normal" in json.loads(_tool_run_backtest(sensitivity))["markets"][TARGET]
    declared = strategy_creation.discovery_plan("T307").hypothesis_id
    control, _ = without_entry_filter(SPEC)
    create = {"name": "Volume", "type": "rule_engine", "symbol": TARGET, "hypothesis_id": declared}
    with pytest.raises(HTTPException, match="timeframe"):
        local_client.create_strategy(**create, timeframe="1h", params={"spec": SPEC})
    with pytest.raises(HTTPException, match="control"):
        local_client.create_strategy(**create, timeframe="4h", params={"spec": control})
    assert not strategy_creation.discovery_plan("T307").strategy_id
    candidate = local_client.create_strategy(**create, timeframe="4h", params={"spec": SPEC})
    assert candidate["strategy_id"] == strategy_creation.discovery_plan("T307").strategy_id
    with get_db() as conn:
        assert [tuple(r) for r in conn.execute("SELECT symbol, timeframe FROM strategies")] == [(TARGET, "4h")]


@pytest.mark.parametrize(("asset", "error"), [("ETH", "comparison only"), ("BTC", "timeframe")])
def test_sandbox_registration_checks_real_metadata_before_mint(
    internal: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, asset: str, error: str,
) -> None:
    from forven.agents import tools_backtesting as tools
    from forven.strategies import imported, intake

    assert strategy_creation.record_preview(kind="entry_filter", request={"target": TARGET, "peer": PEER}, trials=2)
    monkeypatch.setattr(tools, "__file__", str(tmp_path / "agents" / "tools_backtesting.py"))
    monkeypatch.setattr(imported, "__file__", str(tmp_path / "__init__.py"))
    monkeypatch.setattr("forven.selfheal.validate_strategy_code", lambda code: {"valid": True, "code": code})
    monkeypatch.setattr("forven.strategies.registry.discover", lambda **kw: None)
    monkeypatch.setattr("forven.strategies.registry.assert_custom_module_safe", lambda *a: None)
    monkeypatch.setattr(intake, "_resolve_targeted_custom_module",
                        lambda file_path, **kw: ("blocked", str(file_path), "blocked.py"))
    monkeypatch.setattr(intake, "_unusable_market", lambda *a: None)
    monkeypatch.setattr("forven.sandbox.strategy_worker.validate_custom_module_isolated", lambda *a, **kw: {
        "ok": True, "type_name": "blocked", "asset": asset, "certified": True,
        "canonical_params": {"_timeframe": "1h"},
    })
    # The intake check must use the isolated worker's market, even if the caller
    # claimed a different one. Refused drafts cannot later slip through auto-intake.
    result = tools._tool_register_strategy({
        "type_name": "blocked", "code": 'TYPE_NAME = "blocked"\n', "asset": TARGET,
        "hypothesis_id": strategy_creation.discovery_plan("T307").hypothesis_id,
    })
    assert error in result
    assert not (tmp_path / "strategies" / "custom" / "blocked.py").exists()
    assert not list(tmp_path.glob("dropzone_*.py"))
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM strategies").fetchone()
