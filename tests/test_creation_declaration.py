"""Phase 2 scheduler-owned comparisons. Never call a model or register with a live backend."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import replace
import json
from unittest.mock import AsyncMock

import pandas as pd
import pytest
from fastapi import HTTPException

from forven import creation_markets, discovery, strategy_creation as creation
from forven.agents import runner, tool_registry, tools_backtesting as tools, tools_research
from forven.agents.context import reset_tool_context, set_tool_context
from forven.backtesting import BacktestingClient
from forven.creation_experiment import assigned_prototype
from forven.db import get_db, kv_get, kv_set
from forven.strategies import backtest, candidate_checks
from forven.system_pause import set_system_mode
from tests.test_strategy_discovery import END, MARKETS, _flat, _pattern, _probe


@pytest.fixture
def challenge(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    yield from _assigned_challenge(monkeypatch, _probe())


def _assigned_challenge(monkeypatch: pytest.MonkeyPatch, probe: discovery.Probe) -> Iterator[dict]:
    set_system_mode("auto")
    monkeypatch.setenv("FORVEN_RESEARCH_MISSIONS", "1")
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    monkeypatch.delenv("FORVEN_ALLOW_MAINNET", raising=False)
    monkeypatch.delenv("FORVEN_ALLOW_PROPR_LIVE", raising=False)
    monkeypatch.setattr("forven.config.get_execution_mode", lambda: "paper")
    monkeypatch.setattr(creation, "creation_settings", lambda: {
        "daily_budget": 2, "max_in_flight": 2, "outside_idea_share_pct": 0,
    })
    monkeypatch.setattr(creation_markets, "liquid_universe", lambda: list(MARKETS))
    monkeypatch.setattr(creation, "_research_panel", lambda *a: ([probe], END.isoformat(), 4.5, 2.))
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {
        "backtest_fee_bps": 4.5, "backtest_slippage_bps": 2., "default_leverage": 1.,
    })
    monkeypatch.setattr(candidate_checks, "candidate_window", lambda *a, **kw: {
        "start_date": (END - discovery.FIT).isoformat(), "end_date": (END - discovery.BAR).isoformat(),
    })
    assert creation.run_creation_cycle()["status"] == "queued"
    with get_db() as conn:
        task = conn.execute("SELECT * FROM agent_tasks WHERE json_extract(input_data, "
                            "'$.discovery.kind')='challenge'").fetchone()
        assert "competing_explanation" in task["description"] and "forven_create_strategy" in task["description"]
        assert conn.execute("SELECT count(*) FROM agent_tasks WHERE json_extract(input_data, "
                            "'$.experiment_version')=2").fetchone()[0] == 1
        conn.execute("UPDATE agent_tasks SET status='running' WHERE id=?", (task["id"],))
    payload = json.loads(task["input_data"])
    target, peer = payload["target_symbol"], payload["discovery"]["comparison_market"]
    frames = {target: _pattern(), peer: _pattern(-3., -3.)}

    def load(asset: str, **kwargs: object) -> pd.DataFrame:
        assert kwargs["as_of"] == task["created_at"]
        assert pd.Timestamp(kwargs["end_date"]) == END - discovery.BAR
        frame = frames[asset].loc[pd.Timestamp(kwargs["start_date"]) - 210 * discovery.BAR:].copy()
        frame.attrs["forven_candle_source"] = {"symbol": asset}
        return frame

    monkeypatch.setattr(backtest, "load_backtest_candles", load)
    monkeypatch.setattr(backtest, "_should_use_process_isolation", lambda: False)
    tokens = set_tool_context("strategy-developer", task["display_id"], tools_context="develop")
    try:
        yield {
            "ref": task["display_id"], "task": task, "target": target, "peer": peer, "frames": frames,
            "idea": {
                "title": "Test volume on breakouts", "market_thesis": "More activity improves breakout returns.",
                "mechanism": "Require elevated activity on a range break and hold for six bars.",
                "competing_explanation": "The unfiltered breakout may explain the gain.",
                "disproof": "No improvement after trading costs.", "target_assets": [target],
                "target_timeframes": ["4h"],
            },
            "request": {"asset": target, "timeframe": "4h", "strategy_type": "rule_engine",
                        "compare_entry_filter": True, "params": {"assigned_probe": True}},
        }
    finally:
        reset_tool_context(tokens)


def _declare(challenge: dict) -> creation.DiscoveryPlan:
    answer = json.loads(tools_research._tool_create_hypothesis(challenge["idea"]))
    assert answer.get("ok"), answer
    plan = creation.require_declared_idea(challenge["ref"])
    assert plan and plan.experiment and plan.hypothesis_id == answer["hypothesis_id"]
    return plan


def test_scheduler_freezes_comparison_and_observed_breadth(challenge: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    request = challenge["request"]
    assert "create_hypothesis first" in tools._tool_run_backtest(request)
    missing = {**challenge["idea"], "competing_explanation": ""}
    assert "competing_explanation" in tools_research._tool_create_hypothesis(missing)
    parent = {**challenge["idea"], "derived_from_hypothesis_id": "HYP-other"}
    assert "parent hypothesis" in tools_research._tool_create_hypothesis(parent)
    challenge["idea"].update(source_type="operator_seed", origin_role="operator", origin_model="invented")
    plan = _declare(challenge)
    with get_db() as conn:
        stored = conn.execute("SELECT source_type,origin_agent_id,origin_role,origin_model FROM hypotheses WHERE id=?",
                              (plan.hypothesis_id,)).fetchone()
        assert tuple(stored) == ("agent_original", "strategy-developer", "strategy-developer", None)
    experiment = plan.experiment
    frozen = kv_get(plan.key)
    assert frozen["plan_digest"] == experiment.digest and "measurement" not in frozen
    assert experiment.prior_screen["fit"]["pairs"] == 24 and experiment.prior_trials == discovery.TRIALS
    assert experiment.research_contract["external_sources_allowed"] is False
    assert experiment.params == assigned_prototype("range_break_activity")
    assert experiment.control_params != experiment.params
    assert experiment.declaration.alternative == challenge["idea"]["competing_explanation"]
    assert experiment.declaration.trial_limit == 3
    assert experiment.declaration.preview_limit == 9
    assert set(experiment.data_digests) == {challenge["target"], challenge["peer"], "registration"}
    assert creation.declared_registration_error(challenge["ref"], plan.hypothesis_id)
    calls = []
    simulate = backtest.backtest_strategy

    def record(**kwargs: object) -> dict:
        durable = kv_get(plan.key)
        assert durable["plan_digest"] == frozen["plan_digest"]
        assert durable["measurement"]["state"] == "running"
        calls.append(kwargs["asset"])
        return simulate(**kwargs)

    monkeypatch.setattr(backtest, "backtest_strategy", record)
    raw = tools._tool_run_backtest(request)
    assert raw.startswith("{"), raw
    report = json.loads(raw)
    assert report["markets"][challenge["target"]]["normal"]["proposed"]["later"]["net_pct"] > 0
    assert report["markets"][challenge["peer"]]["normal"]["proposed"]["later"]["net_pct"] < 0
    assert json.loads(tools._tool_run_backtest(request)) == report
    assert len(calls) == 8
    assert creation.discovery_provenance(challenge["ref"])["preview_trials"] == 2
    assert creation.observed_selection_end(challenge["ref"]) == END
    monkeypatch.setattr(backtest, "backtest_strategy", simulate)
    # Exercise the real registration writer. The queue itself is a recording fake.
    monkeypatch.setattr("forven.gauntlet.store.create_or_get_workflow", lambda **kw: {"id": 11})
    monkeypatch.setattr("forven.gauntlet.settings.build_settings_snapshot", lambda: {})
    client = BacktestingClient(base_url="http://127.0.0.1:8003/api")
    monkeypatch.setattr(client._client, "post", lambda *a, **kw: pytest.fail("unexpected external registration"))
    monkeypatch.setattr("forven.backtesting.get_client", lambda: client)
    monkeypatch.setattr(tools, "_check_backtesting_available", lambda: pytest.fail("unexpected health probe"))
    create = {"name": "Assigned filter", "type": "rule_engine", "symbol": challenge["target"],
              "timeframe": "4h", "hypothesis_id": plan.hypothesis_id, "params": report["prototype_params"]}
    try:
        for change in ({"params": experiment.control_params}, {"params": {**experiment.params, "leverage": 3.}},
                       {"type": "ema_cross", "params": {}}, {"timeframe": "1h"}):
            with pytest.raises(HTTPException):
                client.create_strategy(**{**create, **change})
        with get_db() as conn:
            assert not conn.execute("SELECT 1 FROM strategies").fetchone()
        challenge["frames"][challenge["peer"]].iloc[-1, 4] += 1
        with pytest.raises(HTTPException, match="selection data changed"):
            client.create_strategy(**create)
        challenge["frames"][challenge["peer"]].iloc[-1, 4] -= 1
        via_tool = {**create, "strategy_type": create["type"]}
        del via_tool["type"]
        assert "parent strategy" in tools._tool_backtesting(
            "forven_create_strategy", {**via_tool, "parent_strategy_id": "S00002"},
        )
        candidate = json.loads(tools._tool_backtesting("forven_create_strategy", via_tool))
        assert candidate.get("ok"), candidate
        assert candidate["strategy_id"] == creation.discovery_plan(challenge["ref"]).strategy_id
        assert candidate["gauntlet_workflow_id"] == 11
        assert kv_get(plan.key)["registration_preview"]["state"] == "completed"
        assert kv_get(plan.key)["registration_preview"]["strategy_id"] == candidate["strategy_id"]
        assert creation.discovery_provenance(challenge["ref"])["preview_trials"] == 3
        assert creation.discovery_provenance(challenge["ref"])["plan_digest"] == experiment.digest
        assert candidate_checks.check_candidate_trades(candidate["strategy_id"]).status == "unavailable"
        assert creation.discovery_provenance(challenge["ref"])["preview_trials"] == 3
        with get_db() as conn:
            conn.execute("UPDATE agent_tasks SET strategy_id=NULL WHERE id=?", (plan.task_id,))
        with pytest.raises(HTTPException, match="already attempted"):
            client.create_strategy(**create)
    finally:
        client.close()


@pytest.mark.parametrize("actual_model", ["authoring-model", None])
def test_registration_preserves_author_receipt_before_queue_and_after_tool(
    challenge: dict, monkeypatch: pytest.MonkeyPatch, actual_model: str | None,
) -> None:
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO agents(id,name,role) VALUES "
                     "('strategy-developer','Developer','strategy-developer')")
        conn.execute("UPDATE agents SET model='default',model_id='configured-id' WHERE id='strategy-developer'")
    monkeypatch.setattr("forven.agent_spend.task_receipts", lambda conn, ids: (
        {ids[0]: {"provider": "author-provider", "model_id": actual_model}} if actual_model else {}
    ))
    plan = _declare(challenge)
    report = json.loads(tools._tool_run_backtest(challenge["request"]))
    assert report["ok"]
    recorded = []

    def provenance(strategy_id: str) -> tuple:
        with get_db() as conn:
            return tuple(conn.execute(
                "SELECT h.origin_model_id,s.origin_model,s.origin_task_id FROM strategies s "
                "JOIN hypotheses h ON h.id=s.hypothesis_id WHERE s.id=?", (strategy_id,),
            ).fetchone())

    def queue(**kwargs: str) -> dict:
        recorded.append(provenance(kwargs["strategy_id"]))
        return {"id": 88}

    monkeypatch.setattr("forven.gauntlet.store.create_or_get_workflow", queue)
    monkeypatch.setattr("forven.gauntlet.settings.build_settings_snapshot", lambda: {})
    client = BacktestingClient(base_url="http://127.0.0.1:8003/api")
    monkeypatch.setattr(client._client, "request", lambda *a, **kw: pytest.fail("unexpected HTTP request"))
    monkeypatch.setattr("forven.backtesting.get_client", lambda: client)
    try:
        candidate = json.loads(tools._tool_backtesting("forven_create_strategy", {
            "name": "Assigned filter", "strategy_type": "rule_engine", "symbol": challenge["target"],
            "timeframe": "4h", "hypothesis_id": plan.hypothesis_id, "params": report["prototype_params"],
        }))
    finally:
        client.close()
    assert candidate["ok"]
    assert recorded == [provenance(candidate["strategy_id"])] == [(actual_model, actual_model, challenge["ref"])]


@pytest.mark.parametrize(("rule", "floor"), [("strict", 26), ("fair_sample", 37)])
def test_open_positions_are_valued_but_do_not_clear_the_registration_floor(
    challenge: dict, monkeypatch: pytest.MonkeyPatch, rule: str, floor: int,
) -> None:
    from forven import policy

    original = policy.load_pipeline_config

    def configured(*args: object, **kwargs: object) -> dict:
        config = original(*args, **kwargs)
        return {**config, "quick_screen": {**config["quick_screen"], "rule": rule,
                                           "min_trades": floor, "max_window_days": 0}}

    monkeypatch.setattr(policy, "load_pipeline_config", configured)
    # A breakout on the penultimate bar creates an open position in each
    # slice. Both are valued at the close by the actual execution kernel.
    start = END - discovery.FIT
    split = start + int((discovery.FIT // discovery.BAR) * .7) * discovery.BAR
    frame = challenge["frames"][challenge["target"]]
    for boundary in (split, END):
        frame.loc[boundary - 2 * discovery.BAR, ["high", "close", "volume"]] = [103., 102., 200.]
    plan = _declare(challenge)
    report = json.loads(tools._tool_run_backtest(challenge["request"]))
    assert report["ok"]
    primary = report["markets"][plan.market]["normal"]["proposed"]
    for period, count in (("early", 25), ("later", 11)):
        assert primary[period]["trades"] == count and primary[period]["marked_open"] == 1
        assert primary[period]["net_pct"] is not None
    with pytest.raises(ValueError, match=f"{floor - 1} trades"):
        creation.verify_challenge_registration(
            challenge["ref"], hypothesis_id=plan.hypothesis_id, kind="rule_engine", params=report["prototype_params"],
            market=plan.market, timeframe="4h", parent_strategy_id=None, stage="quick_screen",
        )
    receipt = kv_get(plan.key)["registration_preview"]
    assert receipt["status"] == "too_few_trades" and receipt["minimum"] == floor
    assert receipt["trades"] == floor - 1 and "strategy_id" not in receipt


def test_unplanned_search_or_code_cannot_run(challenge: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _declare(challenge)
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kw: pytest.fail("unauthorized preview"))
    monkeypatch.setattr(tools, "_check_backtesting_available", lambda: pytest.fail("unused client"))
    for change in ({"asset": challenge["peer"]}, {"timeframe": "1h"}, {"compare_entry_filter": False},
                   {"params": {"spec": plan.experiment.params["spec"]}}, {"fee_bps": 0}, {"bars": 400}):
        assert tools._tool_run_backtest({**challenge["request"], **change}).startswith(("Backtest error:", "Backtest failed:"))
    assert "parameter search" in tools._tool_optimize_strategy({"strategy_id": "S1"})
    for name in ("forven_run_backtest", "forven_run_optimization", "forven_run_verdict"):
        assert "frozen comparison" in tools._tool_backtesting(name, {})
    assert "Error" in tools._tool_register_strategy({
        "hypothesis_id": plan.hypothesis_id, "code": "raise AssertionError()", "type_name": "different_rule",
    })
    assert "preview_trials" not in creation.discovery_provenance(challenge["ref"])


def test_frozen_rules_match_per_bar_signals(challenge: dict) -> None:
    from forven.strategies.builtin.rule_engine import RuleEngineStrategy

    experiment = _declare(challenge).experiment
    frame = challenge["frames"][challenge["target"]]
    for rules in (experiment.params, experiment.control_params):
        engine = RuleEngineStrategy("paired-check", rules)
        entries = engine.generate_signals(frame)
        positions = (entries.long_entries | entries.short_entries).to_numpy().nonzero()[0]
        assert len(positions) >= 3
        for index in positions[-3:]:
            bar = engine.generate_signal(frame.iloc[:index + 1])
            assert bar.entry_signal
            assert bar.direction == ("long" if entries.long_entries.iloc[index] else "short")


def test_an_incorrect_receipt_cannot_consume_the_durable_intent(challenge: dict) -> None:
    plan = _declare(challenge)
    experiment = plan.experiment
    assert creation.begin_challenge(challenge["ref"], experiment, experiment.data_digests) is None
    _, _, study = creation.paired_assignment(challenge["ref"])
    request = {**experiment.preview_request(study), "target": experiment.peer}
    assert not creation.record_preview(kind="entry_filter", request=request, trials=2, report={
        "prototype_params": experiment.params, "markets": {experiment.peer: {"normal": {}, "double_cost": {}}},
    })
    assert not creation.record_preview(kind="entry_filter", request=experiment.preview_request(study), trials=2, report={
        "prototype_params": experiment.params, "markets": {
            market: {"normal": "unknown", "double_cost": "unknown"} for market in (experiment.market, experiment.peer)
        },
    })
    assert kv_get(plan.key)["measurement"]["state"] == "running"
    assert "preview_trials" not in creation.discovery_provenance(challenge["ref"])
    assert creation.declared_registration_error(challenge["ref"], plan.hypothesis_id)


def test_changed_inputs_cannot_publish(challenge: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _declare(challenge)
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kw: pytest.fail("changed evidence"))
    challenge["frames"][challenge["peer"]].iloc[-1, 4] += 1
    assert "declared inputs" in tools._tool_run_backtest(challenge["request"])
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "0")
    assert "disabled" in tools._tool_run_backtest(challenge["request"])
    assert "disabled" in creation.declared_registration_error(challenge["ref"], plan.hypothesis_id)
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {"backtest_fee_bps": 0})
    assert "fees" in tools._tool_run_backtest(challenge["request"])
    monkeypatch.setattr("forven.api_core.get_settings", lambda: {})
    frozen = deepcopy(kv_get(plan.key))
    frozen["experiment"]["params"]["leverage"] = 3.
    kv_set(plan.key, frozen)
    assert "changed" in tools._tool_run_backtest(challenge["request"])


def test_changed_source_blocks_even_identical_candles_before_preview(
    challenge: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("forven.data.get_dataset_source", lambda *a: "declared-source")
    plan = _declare(challenge)
    monkeypatch.setattr("forven.data.get_dataset_source", lambda *a: "replacement-source")
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kw: pytest.fail("changed source reached kernel"))
    assert "declared inputs" in tools._tool_run_backtest(challenge["request"])
    assert "measurement" not in kv_get(plan.key)


def test_assignment_cannot_downgrade_or_relabel(challenge: dict) -> None:
    with get_db() as conn:
        before = conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone()[0]
        conn.execute("UPDATE agent_tasks SET input_data=json_remove(input_data,'$.experiment_version') WHERE id=?",
                     (challenge["task"]["id"],))
    assert "original scheduled" in tools_research._tool_create_hypothesis(challenge["idea"])
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM hypotheses").fetchone()[0] == before


@pytest.mark.parametrize("state", ["enabled", "disabled", "cutoff"])
def test_worker_uses_only_the_assigned_protocol(
    challenge: dict, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    """The authoritative task instructions apply even when an old saved ROLE recommends variant search."""
    with get_db() as conn:
        conn.execute("UPDATE agent_tasks SET status='pending' WHERE id=?", (challenge["task"]["id"],))
    if state == "disabled":
        monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "0")
    if state == "cutoff":
        monkeypatch.setattr("forven.research_holdout.protected_cutoff", lambda *a, **kw: END - discovery.BAR)
    captured = {}

    async def fake(provider: str, model: str, messages: list, system: str, **kwargs: object) -> tuple:
        captured["system"] = system
        captured["names"] = {tool["name"] for tool in kwargs["tools"]}
        captured["optimization"] = await tool_registry.execute_tool("forven_run_optimization", {})
        captured["unknown"] = await tool_registry.execute_tool("mcp_unknown_search", {})
        captured["idea"] = await tool_registry.execute_tool("create_hypothesis", challenge["idea"])
        return "Evidence pending.", {}

    monkeypatch.setattr(runner, "_call_with_tools", fake)
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda *a: True)
    monkeypatch.setattr(runner, "read_workspace", lambda *a, **kw: "Old role. Try a few variants.")
    monkeypatch.setattr(runner, "append_workspace", lambda *a, **kw: pytest.fail("unexpected profile edit"))
    agent = {"id": "strategy-developer", "name": "Developer", "model": "openai", "model_id": "gpt-5.2"}
    result = asyncio.run(runner.run_agent_task(agent, dict(challenge["task"])))
    if state != "enabled":
        assert not captured and ("disabled" if state == "disabled" else "permitted research") in str(result)
        return
    assert "Old role" in captured["system"] and creation.CHALLENGE_PROTOCOL in captured["system"]
    assert captured["names"] == creation.CHALLENGE_TOOLS
    assert "Permission denied" in captured["optimization"] and "Permission denied" in captured["unknown"]
    assert json.loads(captured["idea"])["ok"]


@pytest.mark.parametrize("case", ["success", "thin", "disabled", "partial"])
def test_worker_persists_verified_tool_outcomes(
    challenge: dict, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """Exercise the actual task, audit, registration and blocking paths with recorded effects."""
    task = challenge["task"]
    with get_db() as conn:
        conn.execute("UPDATE agent_tasks SET status='pending' WHERE id=?", (task["id"],))
    calls, queued = [], []
    kernel = backtest.backtest_strategy

    def simulate(**kwargs: object) -> dict:
        calls.append(kwargs["asset"])
        if case == "partial" and len(calls) == 3:
            raise ValueError("The cost-stress observation is unavailable.")
        result = kernel(**kwargs)
        if case == "disabled" and len(calls) == 9:
            monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "0")
        return result

    def queue(**kwargs: object) -> dict:
        queued.append(kwargs["strategy_id"])
        return {"id": 11}

    replies = {}

    async def model(*args: object, **kwargs: object) -> tuple[str, dict]:
        async def invoke(name: str, payload: dict) -> dict:
            replies[name] = json.loads(await tool_registry.execute_tool(name, payload))
            return replies[name]

        idea = await invoke("create_hypothesis", challenge["idea"])
        report = await invoke("run_backtest", challenge["request"])
        if report["ok"]:
            await invoke("forven_create_strategy", {
                "name": "Assigned filter", "strategy_type": "rule_engine", "symbol": challenge["target"],
                "timeframe": "4h", "hypothesis_id": idea["hypothesis_id"], "params": report["prototype_params"],
            })
        return "The comparison is complete.", {}

    if case == "thin":
        monkeypatch.setattr(candidate_checks, "_effective_trades", lambda *a: 0)
    monkeypatch.setattr(backtest, "backtest_strategy", simulate)
    monkeypatch.setattr("forven.gauntlet.store.create_or_get_workflow", queue)
    monkeypatch.setattr("forven.gauntlet.settings.build_settings_snapshot", lambda: {})
    monkeypatch.setattr("forven.reporter.broadcast_agent_task", AsyncMock())
    monkeypatch.setattr(runner, "_call_with_tools", model)
    monkeypatch.setattr(runner, "_provider_has_credentials", lambda *a: True)
    monkeypatch.setattr(runner, "read_workspace", lambda *a, **kw: "Saved developer role.")
    monkeypatch.setattr(runner, "append_workspace", lambda *a, **kw: None)
    client = BacktestingClient(base_url="http://127.0.0.1:8003/api")
    monkeypatch.setattr(client._client, "request", lambda *a, **kw: pytest.fail("unexpected HTTP request"))
    monkeypatch.setattr("forven.backtesting.get_client", lambda: client)
    agent = {"id": "strategy-developer", "name": "Developer", "model": "openai", "model_id": "gpt-5.2"}
    try:
        output = asyncio.run(runner.run_agent_task(agent, dict(task)))
    finally:
        client.close()
    with get_db() as conn:
        row = conn.execute("SELECT status,error,strategy_id,output_data FROM agent_tasks WHERE id=?",
                           (task["id"],)).fetchone()
        count = conn.execute("SELECT COUNT(*) FROM strategies").fetchone()[0]
    stored = json.loads(row["output_data"])
    assert len(calls) == (3 if case == "partial" else 9)
    assert replies["run_backtest"]["ok"] is (case != "partial")
    ledger, _ = runner._build_tool_ledger(task["display_id"])
    assert ("[FAILED] run_backtest" if case == "partial" else "[ok] run_backtest") in ledger
    if case == "success":
        assert row["status"] == "done" and count == 1 and queued == [row["strategy_id"]]
        assert "[ok] run_backtest" in stored["response"] and "[FAILED]" not in output["response"]
        assert all(event["ok"] for event in stored["tool_trace"])
        measurement = kv_get(f"forven:creation_plan:{task['id']}")["measurement"]
        assert "ok" not in measurement["report"]
        assert measurement["report"] == {k: v for k, v in replies["run_backtest"].items() if k != "ok"}
    else:
        assert row["status"] == "blocked" and not count and not queued and not row["strategy_id"]
        assert row["error"] == stored["reason"] == output["reason"]
        reason = {"thin": "0 trades", "disabled": "disabled", "partial": "cost-stress observation"}[case]
        assert reason in row["error"]
        if case == "disabled":
            saved = kv_get(f"forven:creation_plan:{task['id']}")["registration_preview"]
            assert saved["state"] == "incomplete" and saved["trades"] > 0 and saved["digest"]
            assert "strategy_id" not in saved and "disabled" in saved["reason"]
            assert creation.discovery_provenance(challenge["ref"])["preview_trials"] == 3


def test_markets_must_both_be_complete_before_declaration(challenge: dict) -> None:
    challenge["frames"][challenge["peer"]].iloc[-2, 5] = float("nan")
    answer = json.loads(tools_research._tool_create_hypothesis(challenge["idea"]))
    assert not answer["ok"] and "funding" in answer["error"]
    assert not creation.discovery_plan(challenge["ref"]).hypothesis_id


@pytest.mark.parametrize("change", ["rule", "ceiling"])
def test_registration_sample_cannot_widen_after_measurement(
    challenge: dict, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from forven import policy

    original = policy.load_pipeline_config
    settings = {"rule": "strict" if change == "rule" else "fair_sample", "min_trades": 40, "max_window_days": 1460}

    def configured(*args: object, **kwargs: object) -> dict:
        config = original(*args, **kwargs)
        return {**config, "quick_screen": {**config["quick_screen"], **settings}}

    monkeypatch.setattr(policy, "load_pipeline_config", configured)
    plan = _declare(challenge)
    sample = plan.experiment.registration_sample
    assert plan.experiment.minimum_trades == 40
    assert sample.rule == settings["rule"]
    assert sample.required_trades == (40 if change == "rule" else 15)
    assert json.loads(tools._tool_run_backtest(challenge["request"]))["ok"]
    if change == "rule":
        settings["rule"] = "fair_sample"
    else:
        settings["max_window_days"] = 2920
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kw: pytest.fail("stale registration check"))
    assert "sample policy changed" in creation.declared_registration_error(challenge["ref"], plan.hypothesis_id)
    assert "registration_preview" not in kv_get(plan.key)


@pytest.fixture
def btc_challenge(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    evidence = replace(_probe().fit, supporting=MARKETS[1:], markets=3)
    probe = discovery.Probe("range_break", "btc_rel_strength", evidence, evidence, trials=discovery.PANEL_TRIALS)
    monkeypatch.setattr(creation_markets, "pick_creation_markets", lambda *a, **kw: list(MARKETS[1:3]))
    for case in _assigned_challenge(monkeypatch, probe):
        reference = _flat()
        reference["open"] = reference["close"] = [100. - i * .001 for i in range(len(reference))]
        reference["high"], reference["low"] = reference["close"] + 1, reference["close"] - 1
        case["frames"][discovery.BTC_REFERENCE] = reference
        case["idea"].update(title="BTC relative strength", market_thesis="Relative strength improves breakouts.",
                            mechanism="Require seven-day relative strength versus BTC before entering.")
        yield case


def test_btc_reference_is_in_scope_only_for_the_paired_preview(
    btc_challenge: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = btc_challenge
    assert "Do not call forven_create_strategy" in case["task"]["description"]
    assert "Register only" not in case["task"]["description"]
    assert f"{case['peer']} for comparison only" in case["task"]["description"]
    plan = _declare(case)
    contract = plan.experiment.research_contract
    assert set(contract["available_datasets"]) == {f"{market}-4h" for market in case["frames"]}
    assert contract["reference_only_datasets"] == ["BTC/USDT-4h"]
    assert set(plan.experiment.data_digests) == set(case["frames"])
    assert "registration" not in plan.experiment.declaration.diagnostics
    assert (plan.experiment.declaration.trial_limit, plan.experiment.declaration.preview_limit) == (2, 8)
    forged = plan.experiment.model_dump()
    forged["declaration"].update(trial_limit=3, preview_limit=9)
    with pytest.raises(ValueError, match="trial or preview limit"):
        type(plan.experiment).model_validate(forged)
    forged["declaration"]["diagnostics"].append("registration")
    with pytest.raises(ValueError, match="registration allowance"):
        type(plan.experiment).model_validate(forged)
    report = json.loads(tools._tool_run_backtest(case["request"]))
    assert report["ok"] and "BTC reference" in report["registration_block"]
    assert creation.challenge_stop_reason(plan.task_id) == report["registration_block"]
    with get_db() as conn:
        assert creation.challenge_tools(conn, case["ref"]) == {"create_hypothesis", "run_backtest"}
    assert "Permission denied" in asyncio.run(tool_registry.execute_tool("forven_create_strategy", {}))
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kw: pytest.fail("unavailable registration preview"))
    client = BacktestingClient(base_url="http://127.0.0.1:8003/api")
    monkeypatch.setattr(client._client, "request", lambda *a, **kw: pytest.fail("unexpected HTTP request"))
    try:
        with pytest.raises(HTTPException, match="BTC reference"):
            client.create_strategy(name="Strength", type="rule_engine", hypothesis_id=plan.hypothesis_id,
                                   params=report["prototype_params"], symbol=case["target"], timeframe="4h")
    finally:
        client.close()
    with get_db() as conn:
        assert not conn.execute("SELECT 1 FROM strategies").fetchone()
    assert "registration_preview" not in kv_get(plan.key)


def test_a_new_holdout_boundary_stops_even_an_ambient_read_override(
    challenge: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import research_holdout

    _declare(challenge)
    monkeypatch.setattr(research_holdout, "protected_cutoff", lambda *a, **kw: END - discovery.BAR)
    monkeypatch.setattr(backtest, "load_backtest_candles", lambda *a, **kw: pytest.fail("expanded local read"))
    with research_holdout.unsealed():
        assert "permitted research period" in tools._tool_run_backtest(challenge["request"])


def test_ambiguous_attempt_cannot_replay_or_register(challenge: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _declare(challenge)
    calls = []

    def crash(**kwargs: object) -> dict:
        calls.append(kwargs["asset"])
        raise RuntimeError("interrupted")

    monkeypatch.setattr(backtest, "backtest_strategy", crash)
    assert "failed" in tools._tool_run_backtest(challenge["request"])
    assert "unresolved attempt" in tools._tool_run_backtest(challenge["request"])
    assert len(calls) == 1
    receipt = kv_get(plan.key)["measurement"]
    assert receipt["state"] == "incomplete" and receipt["ended_at"] and not receipt["completed_legs"]
    assert "preview_trials" not in creation.discovery_provenance(challenge["ref"])
    assert creation.declared_registration_error(challenge["ref"], plan.hypothesis_id)


@pytest.mark.parametrize("changed", [
    "fee", "partitions", "source", "cutoff", "market", "asset", "candle_symbol", "data_source",
    "source_disagreement", "short_curve", "flat_return", "bad_open_marker",
])
def test_changed_engine_receipts_block_the_remaining_trials(
    challenge: dict, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    plan = _declare(challenge)
    calls = []
    simulate = backtest.backtest_strategy

    def changed_inputs(**kwargs: object) -> dict:
        calls.append(kwargs["asset"])
        result = simulate(**kwargs)
        metrics = result["metrics"]
        if changed == "fee":
            metrics["execution_contract"]["fee_bps"] = 0
        elif changed == "partitions":
            metrics["in_sample"]["end_date"] = metrics["out_of_sample"]["end_date"]
        elif changed == "source":
            metrics["execution_contract"]["execution_identity"].update(source_sha256="0" * 64,
                                                                         loaded_source_sha256="0" * 64)
        elif changed in {"market", "asset", "candle_symbol"}:
            result[changed] = challenge["peer"]
        elif changed == "data_source":
            result["data_source"] = metrics["data_source"] = "unexpected-source"
        elif changed == "source_disagreement":
            metrics["data_source"] = "unexpected-source"
        elif changed == "short_curve":
            result["equity_curve"] = result["equity_curve"][36:]
        elif changed == "flat_return":
            metrics["total_return_pct"] = 1.5
        elif changed == "bad_open_marker":
            result["trades"][0]["open_at_end"] = "no"
        else:
            monkeypatch.setattr("forven.research_holdout.protected_cutoff", lambda *a, **kw: END - discovery.BAR)
        return result

    monkeypatch.setattr(backtest, "backtest_strategy", changed_inputs)
    raw = tools._tool_run_backtest(challenge["request"])
    assert calls == [challenge["target"]]
    if changed == "cutoff":
        assert "could not be verified" in raw
        assert len(kv_get(plan.key)["measurement"]["completed_legs"]) == 1
    else:
        answer = json.loads(raw)
        assert not answer["ok"]
        assert "changed" in answer["markets"][challenge["target"]]["unavailable"]
        assert "preview_trials" not in creation.discovery_provenance(challenge["ref"])
    assert kv_get(plan.key)["measurement"]["state"] == "incomplete"
    assert creation.declared_registration_error(challenge["ref"], plan.hypothesis_id)


def test_partial_result_retains_only_its_verified_legs(challenge: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _declare(challenge)
    simulate = backtest.backtest_strategy

    def fail_cost_stress(**kwargs: object) -> dict:
        if kwargs["fee_bps"] > plan.experiment.fee_bps:
            raise ValueError("No stress observation.")
        return simulate(**kwargs)

    monkeypatch.setattr(backtest, "backtest_strategy", fail_cost_stress)
    assert not json.loads(tools._tool_run_backtest(challenge["request"]))["ok"]
    record = kv_get(plan.key)["measurement"]
    assert record["state"] == "incomplete" and record["reason"] == "No stress observation."
    assert [leg["variant"] for leg in record["completed_legs"]] == ["proposed", "control"]
    assert creation.discovery_provenance(challenge["ref"])["preview_trials"] == 2
    assert creation.declared_registration_error(challenge["ref"], plan.hypothesis_id)


@pytest.mark.parametrize("stop_after", [1, 2, 8])
def test_disable_preserves_only_issued_receipts_and_no_retry(
    challenge: dict, monkeypatch: pytest.MonkeyPatch, stop_after: int,
) -> None:
    plan = _declare(challenge)
    simulate = backtest.backtest_strategy
    calls = []

    def disable(**kwargs: object) -> dict:
        calls.append(kwargs["asset"])
        result = simulate(**kwargs)
        if len(calls) == stop_after:
            monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "0")
        return result

    monkeypatch.setattr(backtest, "backtest_strategy", disable)
    assert "disabled" in tools._tool_run_backtest(challenge["request"])
    record = kv_get(plan.key)["measurement"]
    assert record["state"] == "incomplete" and "disabled" in record["reason"] and record["ended_at"]
    assert "report" not in record and len(record["completed_legs"]) == stop_after
    monkeypatch.setenv("FORVEN_RESEARCH_PHASE2", "1")
    assert "unresolved attempt" in tools._tool_run_backtest(challenge["request"])
    assert len(calls) == stop_after
    assert creation.discovery_provenance(challenge["ref"])["preview_trials"] == min(stop_after, 2)
    assert creation.declared_registration_error(challenge["ref"], plan.hypothesis_id)


def test_stopped_task_keeps_the_last_issued_receipt_but_cannot_publish(
    challenge: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _declare(challenge)
    simulate = backtest.backtest_strategy
    calls = []

    def stop(**kwargs: object) -> dict:
        calls.append(kwargs["asset"])
        result = simulate(**kwargs)
        with get_db() as conn:
            conn.execute("UPDATE agent_tasks SET status='blocked' WHERE id=?", (plan.task_id,))
        return result

    monkeypatch.setattr(backtest, "backtest_strategy", stop)
    assert "no longer running" in tools._tool_run_backtest(challenge["request"])
    assert calls == [plan.market]
    record = kv_get(plan.key)["measurement"]
    assert record["state"] == "incomplete" and "report" not in record
    assert len(record["completed_legs"]) == creation.discovery_provenance(challenge["ref"])["preview_trials"] == 1
    assert creation.declared_registration_error(challenge["ref"], plan.hypothesis_id)
    with get_db() as conn:
        assert conn.execute("SELECT status FROM agent_tasks WHERE id=?", (plan.task_id,)).fetchone()[0] == "blocked"


@pytest.mark.parametrize("failure", ["too_few_trades", "fee", "hash", "flat_count"])
def test_ninth_preview_fails_before_registration_and_cannot_repeat(
    challenge: dict, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    if failure == "flat_count":
        from forven import policy

        original = policy.load_pipeline_config

        def configured(*args: object, **kwargs: object) -> dict:
            config = original(*args, **kwargs)
            return {**config, "quick_screen": {**config["quick_screen"], "rule": "strict", "min_trades": 1000}}

        monkeypatch.setattr(policy, "load_pipeline_config", configured)
    # The primary can have more history than the common paired selection.
    monkeypatch.setattr(candidate_checks, "candidate_window", lambda asset, *a, **kw: {
        "start_date": (END - discovery.FIT + (0 if asset == challenge["target"] else 30) * discovery.BAR).isoformat(),
        "end_date": (END - discovery.BAR).isoformat(),
    })
    plan = _declare(challenge)
    assert plan.experiment.data_digests["registration"] != plan.experiment.data_digests[challenge["target"]]
    report = json.loads(tools._tool_run_backtest(challenge["request"]))
    monkeypatch.setattr("forven.gauntlet.store.create_or_get_workflow", lambda **kw: pytest.fail("unverified queue"))
    simulate = backtest.backtest_strategy
    calls = []

    def check(**kwargs: object) -> dict:
        assert kv_get(plan.key)["registration_preview"]["state"] == "running"
        with get_db() as conn:
            assert not conn.execute("SELECT 1 FROM strategies").fetchone()
        calls.append(kwargs["asset"])
        result = simulate(**kwargs)
        if failure == "fee":
            result["metrics"]["execution_contract"]["fee_bps"] = 0
        elif failure == "hash":
            result["metrics"]["scored_input_sha256"] = "0" * 64
        elif failure == "flat_count":
            assert (len(result["is_trades"]), len(result["trades"])) == (25, 11)
            result["metrics"]["total_trades"] = 1001
        return result

    if failure == "too_few_trades":
        monkeypatch.setattr(candidate_checks, "_effective_trades", lambda *a: 0)
    monkeypatch.setattr(backtest, "backtest_strategy", check)
    client = BacktestingClient(base_url="http://127.0.0.1:8003/api")
    monkeypatch.setattr(client._client, "post", lambda *a, **kw: pytest.fail("unexpected external registration"))
    monkeypatch.setattr("forven.backtesting.get_client", lambda: client)
    monkeypatch.setattr(tools, "_check_backtesting_available", lambda: pytest.fail("unexpected health probe"))
    create = {"name": "Assigned filter", "strategy_type": "rule_engine", "symbol": challenge["target"],
              "timeframe": "4h", "hypothesis_id": plan.hypothesis_id, "params": report["prototype_params"]}
    try:
        first = json.loads(tools._tool_backtesting("forven_create_strategy", create))
        retry = json.loads(tools._tool_backtesting("forven_create_strategy", {**create, "name": "relabelled"}))
        assert "error" in first and "already attempted" in retry["error"]
        assert calls == [challenge["target"]]
        if failure == "too_few_trades":
            assert "0 trades" in first["error"] and "stop" in first["error"]
        else:
            assert ("trade partitions" if failure == "flat_count" else "contract changed") in first["error"]
            assert kv_get(plan.key)["registration_preview"]["state"] == "incomplete"
            assert creation.discovery_provenance(challenge["ref"])["preview_trials"] == 2
        with get_db() as conn:
            assert not conn.execute("SELECT 1 FROM strategies").fetchone()
    finally:
        client.close()
