"""Only completed previews of a verified internal idea add to selection breadth."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from forven import strategy_creation as creation
from forven.agents import tools_backtesting as tools
from forven.agents.context import reset_tool_context, set_tool_context
from forven.db import get_db
from forven.discovery import TRIALS, VERSION


def _task(ref: str = "T801", *, kind: str = "explore", **overrides: object) -> None:
    key = "range_break_activity" if kind == "challenge" else "liquidity_recovery"
    payload = {
        "origin_mode": "autonomous_creation", "target_symbol": "ETH/USDT",
        "discovery": {
            "kind": kind, "mechanism_id": key, "version": VERSION, "comparison_market": "BTC/USDT",
            "end_exclusive": "2024-01-01" if kind == "challenge" else None,
            "trials": 9999, "preview_trials": 9999,
        },
        **overrides,
    }
    with get_db() as conn:
        conn.execute(
            """INSERT INTO agent_tasks(display_id, agent_id, type, status, source, input_data)
               VALUES (?, 'strategy-developer', 'generate_strategies', 'running', 'system', ?)""",
            (ref, json.dumps(payload)),
        )


@contextmanager
def _running(
    ref: str | None = "T801", agent: str | None = "strategy-developer", context: str | None = "develop",
) -> Iterator[None]:
    tokens = set_tool_context(agent, ref, tools_context=context)
    try:
        yield
    finally:
        reset_tool_context(tokens)


def _ledgers() -> list[dict[str, int]]:
    with get_db() as conn:
        return [json.loads(row[0]) for row in conn.execute("SELECT value FROM kv WHERE key LIKE 'forven:creation_trials:%'")]


def test_assigned_worker_declares_one_idea_and_cannot_replace_or_rewrite_it(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.agents.tools_research import _tool_create_hypothesis, _tool_update_hypothesis_fields
    from tests.test_strategy_creation import _idea_params

    _task()
    monkeypatch.setattr("forven.system_pause.get_system_mode", lambda: "auto")
    with _running():
        assert "ETH/USDT" in json.loads(_tool_create_hypothesis(_idea_params()))["error"]
        params = _idea_params(title="Volume after a drawdown", target_assets=["ETH/USDT"])
        hypothesis_id = json.loads(_tool_create_hypothesis(params))["hypothesis_id"]
        assert creation.require_declared_idea("T801").hypothesis_id == hypothesis_id
        other = json.loads(_tool_create_hypothesis({**params, "title": "A different rule"}))
        assert not other["ok"] and other["hypothesis_id"] == hypothesis_id
        assert not json.loads(_tool_update_hypothesis_fields({
            "hypothesis_id": hypothesis_id, "mechanism": "Choose the winning market.",
        }))["ok"]
    with get_db() as conn:
        rows = conn.execute("SELECT id, mechanism FROM hypotheses WHERE id != 'HYP-LEGACY'")
        assert [tuple(r) for r in rows] == [(hypothesis_id, params["mechanism"])]
        conn.execute("UPDATE agent_tasks SET input_data=json_set(input_data,'$.target_symbol','ADA/USDT')")
    assert "changed" in creation.declared_registration_error("T801", hypothesis_id)
    with pytest.raises(ValueError, match="changed"):
        creation.require_declared_idea("T801")


def test_concurrent_declarations_have_one_winner_and_no_orphan_idea(forven_db: object) -> None:
    _task()

    def declare(index: int) -> str | None:
        try:
            return creation.declare_discovery_idea("T801", {
                "title": f"Attempt {index}", "market_thesis": "Continuation", "mechanism": "Look for volume",
                "source_type": "test", "target_assets": ["ETH/USDT"], "target_timeframes": ["4h"],
            })["id"]
        except ValueError as exc:
            assert "already declared" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=4) as workers:
        ids = [value for value in workers.map(declare, range(4)) if value]
    assert ids == [creation.require_declared_idea("T801").hypothesis_id]
    with get_db() as conn:
        assert [row[0] for row in conn.execute("SELECT id FROM hypotheses WHERE id != 'HYP-LEGACY'")] == ids


@pytest.mark.parametrize("change", ["mechanism", "disproof", "target_timeframes", "design"])
def test_another_writer_cannot_change_the_question_after_preview(forven_db: object, change: str) -> None:
    from forven.hypotheses import update_hypothesis
    from tests.test_strategy_creation import _idea_params

    _task()
    fields = _idea_params(target_assets=["ETH/USDT"])
    idea = creation.declare_discovery_idea("T801", {**fields, "source_type": "test"})
    with _running():
        assert creation.record_preview(kind="entry_filter", request={"spec": {}}, trials=2)
    # An operator note leaves the original research question intact.
    update_hypothesis(idea["id"], operator_notes="Needs review.")
    assert creation.declared_registration_error("T801", idea["id"]) is None
    if change == "design":
        with get_db() as conn:
            conn.execute("UPDATE agent_tasks SET input_data=json_set(input_data,'$.discovery.design','delay')")
    else:
        update_hypothesis(idea["id"], **{change: ["15m"] if change == "target_timeframes" else "After the fact"})
    with pytest.raises(ValueError, match="changed"):
        creation.require_declared_idea("T801")
    assert "changed" in creation.declared_registration_error("T801", idea["id"])
    # Catch a concurrent update during the simulated comparison, before
    # returning its measurements or adding a trial under a different idea.
    with _running():
        assert not creation.record_preview(kind="entry_filter", request={"spec": {"changed": True}}, trials=2)
        with pytest.raises(ValueError, match="changed"):
            creation.record_backtest_preview(
                kind="run_backtest", request={"timeframe": "4h", "end_date": "2023-12-01"},
                result={"end_date": "2023-12-01", "metrics": {"total_trades": 5}},
            )
    assert sum(_ledgers()[0].values()) == 2


def test_only_the_fixed_study_requires_its_assigned_interval(forven_db: object) -> None:
    from tests.test_strategy_creation import _idea_params

    _task()
    _task("T802", kind="challenge")
    fields = _idea_params(target_assets=["ETH/USDT"], target_timeframes=["15m", "1h"], source_type="test")
    idea = creation.declare_discovery_idea("T801", fields)
    assert creation.require_declared_idea("T801").timeframes == ("15m", "1h")
    assert creation.declared_registration_error("T801", idea["id"]) is None
    with pytest.raises(ValueError, match="4h"):
        creation.declare_discovery_idea("T802", fields)
    creation.declare_discovery_idea("T802", {**fields, "target_timeframes": ["1h", "4h"]})
    assert creation.require_declared_idea("T802").timeframes == ("4h",)
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM hypotheses WHERE id != 'HYP-LEGACY'").fetchone()[0] == 2


def test_earlier_id_only_declarations_keep_their_original_checks(forven_db: object) -> None:
    from forven.db import kv_set
    from tests.test_strategy_creation import _idea_params

    _task()
    with get_db() as conn:
        conn.execute("UPDATE agent_tasks SET input_data=json_set(input_data,'$.discovery.design','delay')")
    idea = creation.declare_discovery_idea("T801", _idea_params(target_assets=["ETH/USDT"], source_type="test"))
    plan = creation.require_declared_idea("T801")
    original = {key: value for key, value in plan.study.items() if key != "design"}
    kv_set(plan.key, {"study": original, "hypothesis_id": idea["id"]})
    assert creation.declared_registration_error("T801", idea["id"]) is None
    assert "predeclared" in creation.declared_registration_error("T801", "other")
    assert "comparison only" in creation.paired_registration_error("T801", "BTC/USDT")


@pytest.mark.parametrize("kind", ["explore", "challenge"])
def test_task_edits_cannot_erase_research_cost_before_optimizer_submission(forven_db: object, kind: str) -> None:
    from tests.test_strategy_creation import _idea_params

    _task(kind=kind)
    creation.declare_discovery_idea("T801", _idea_params(target_assets=["ETH/USDT"], source_type="test"))
    with _running():
        creation.record_selection_end("4h", "2023-12-01")
        assert creation.record_preview(kind="run_backtest", request={"period": 14})
    original = creation.discovery_provenance("T801")
    assert original["trials"] == (TRIALS if kind == "challenge" else 0) and original["preview_trials"] == 1
    end = creation.observed_selection_end("T801")
    with get_db() as conn:
        conn.execute("UPDATE agent_tasks SET status='done', input_data=NULL")
    assert creation.discovery_provenance("T801") == original
    assert creation.observed_selection_end("T801") == end


@pytest.mark.parametrize("edit", ["missing", "changed", "invalid"])
@pytest.mark.parametrize("kind", ["explore", "challenge"])
def test_feedback_and_rotation_keep_the_declared_question(forven_db: object, edit: str, kind: str) -> None:
    from forven.strategy_diversity import mechanism_outcome_stats
    from tests.test_edge_feedback_loop import _admit, _closes, _insert_strategy
    from tests.test_strategy_creation import _idea_params

    _task(kind=kind, target_symbol="SOL/USDT")
    idea = creation.declare_discovery_idea("T801", _idea_params(source_type="test"))
    _insert_strategy("S1", "rsi_pullback")
    _admit("S1")
    _closes("S1", [-.01] * 5)
    original = "range_break_activity" if kind == "challenge" else "liquidity_recovery"
    cutoff = "2024-01-01" if kind == "challenge" else ""
    changed = json.dumps({
        "origin_mode": "autonomous_creation", "target_symbol": "ETH/USDT",
        "discovery": {"mechanism_id": "inventory_reset", "end_exclusive": "2025-01-01"},
    })
    with get_db() as conn:
        conn.execute("UPDATE strategies SET origin_task_id='T801', hypothesis_id=? WHERE id='S1'", (idea["id"],))
        conn.execute("UPDATE agent_tasks SET status='done', strategy_id='S1', input_data=? WHERE display_id='T801'",
                     ({"missing": None, "changed": changed, "invalid": "broken"}[edit],))
    stats = mechanism_outcome_stats()
    assert set(stats) == {original}
    assert stats[original]["losses"] == 1
    assert creation._previous_questions() == [("SOL/USDT", original, cutoff)]


@pytest.mark.parametrize("defect", ["invalid", "wrong_task", "missing_study", "wrong_source", "wrong_agent"])
def test_damaged_declaration_never_falls_back_to_editable_task(forven_db: object, defect: str) -> None:
    from forven.strategy_diversity import mechanism_outcome_stats
    from tests.test_edge_feedback_loop import _insert_strategy
    from tests.test_strategy_creation import _idea_params

    _task(target_symbol="SOL/USDT")
    creation.declare_discovery_idea("T801", _idea_params(source_type="test"))
    _insert_strategy("S1", "rsi_pullback")
    key = creation.require_declared_idea("T801").key
    with get_db() as conn:
        conn.execute("UPDATE strategies SET origin_task_id='T801' WHERE id='S1'")
        if defect == "wrong_task":
            conn.execute("UPDATE kv SET value=json_set(value,'$.study.task_id',-1) WHERE key=?", (key,))
        elif defect == "wrong_source":
            conn.execute("UPDATE agent_tasks SET source='operator' WHERE display_id='T801'")
        elif defect == "wrong_agent":
            conn.execute("UPDATE agent_tasks SET agent_id='other' WHERE display_id='T801'")
        else:
            conn.execute("UPDATE kv SET value=? WHERE key=?", ("broken" if defect == "invalid" else "{}", key))
    assert mechanism_outcome_stats() == {}
    assert creation._previous_questions() == []


def test_unassigned_and_legacy_research_still_allow_existing_ideas(forven_db: object) -> None:
    _task(discovery=None)
    _task("T802", outside_idea=True)
    _task("T803", origin_mode="operator_idea")
    _task("T804", target_symbol=None)
    _task("T805", discovery={"kind": "explore", "version": VERSION, "mechanism_id": "liquidity_recovery"})
    for ref in ("T801", "T802", "T803", "T804"):
        assert creation.require_declared_idea(ref) is None
        assert creation.paired_registration_error(ref, "BTC/USDT") is None
        assert creation.declared_registration_error(ref, "existing") is None
    # A singular assigned market is still binding when no suitable peer exists.
    assert "ETH/USDT" in creation.paired_registration_error("T805", "BTC/USDT")
    assert "create_hypothesis first" in creation.declared_registration_error("T805", "existing")


def test_only_the_original_study_can_publish_an_assigned_replay(forven_db: object) -> None:
    _task(kind="challenge")
    with _running():
        target, peer, study = creation.paired_assignment("T801")
        request = {"target": target, "peer": peer, "assigned_probe": study}
        with get_db() as conn:
            conn.execute("UPDATE agent_tasks SET input_data=json_set(input_data, "
                         "'$.discovery.mechanism_id','expansion_efficiency') WHERE display_id='T801'")
        assert not creation.record_preview(kind="entry_filter", request=request, trials=2)
        assert not _ledgers()
        assert "comparison only" in creation.paired_registration_error("T801", peer)


def test_canonical_preview_counts_are_task_local_and_never_store_requests(forven_db: object) -> None:
    _task()
    _task("T802", kind="challenge")
    assert creation.discovery_provenance("T801") is None
    assert "preview_trials" not in creation.discovery_provenance("T802")
    assert creation.assignment_markets("T801") == ("ETH/USDT", "BTC/USDT")
    request = {"code": "private strategy", "details": {"token": "test-private", "hours": 4}}
    with _running():
        creation.record_preview(kind="entry_filter", request=request, trials=2)
        creation.record_preview(kind="entry_filter", trials=2, request={
            "details": {"hours": 4, "token": "test-private"}, "code": "private strategy",
        })
        creation.record_preview(kind="run_backtest", request=request)
        creation.record_preview(kind="run_backtest", request={**request, "symbol": "ETH"})
    snapshot = creation.discovery_provenance("T801")
    assert snapshot["trials"] == 0 and snapshot["preview_trials"] == 4
    with _running("T802"):
        creation.record_preview(kind="entry_filter", request=request, trials=2)
    other = creation.discovery_provenance("T802")
    assert other["trials"] == TRIALS and other["preview_trials"] == 2
    ledgers = _ledgers()
    assert sorted(map(len, ledgers)) == [1, 3]
    assert all(re.fullmatch("[0-9a-f]{64}", key) and type(n) is int for item in ledgers for key, n in item.items())


@pytest.mark.parametrize("override", [
    {"origin_mode": "operator_idea"}, {"outside_idea": True}, {"origin_mode": None}, {"discovery": None},
    {"discovery": {"kind": "challenge", "version": VERSION + 1, "mechanism_id": "range_break_activity"}},
    {"discovery": {"kind": "challenge", "version": True, "mechanism_id": "range_break_activity"}},
    {"discovery": {"kind": "explore", "version": VERSION, "mechanism_id": "range_break_activity"}},
])
def test_other_origins_and_invalid_assignments_do_not_contribute(forven_db: object, override: dict) -> None:
    _task(**override)
    with _running():
        creation.record_preview(kind="run_backtest", request={"symbol": "ETH"})
    assert not _ledgers()
    assert creation.assignment_markets("T801") is None
    assert creation.discovery_provenance("T801") is None


@pytest.mark.parametrize("change", [
    "source='user'", "status='done'", "status='pending'", "type='manual'", "agent_id='another-agent'",
    "input_data='not-json'",
])
def test_only_the_running_owned_task_can_add_previews(forven_db: object, change: str) -> None:
    _task()
    with get_db() as conn:
        conn.execute(f"UPDATE agent_tasks SET {change} WHERE display_id='T801'")
    with _running():
        creation.record_preview(kind="run_backtest", request={"symbol": "ETH"})
    assert not _ledgers()
    assert creation.assignment_markets("T801") is None


def test_absent_or_other_tool_context_and_invalid_requests_are_ignored(forven_db: object) -> None:
    _task(target_symbol=None)
    assert creation.assignment_markets("T801") is None
    for kwargs in (
        {"ref": None}, {"ref": "T1"}, {"agent": None}, {"agent": "other"},
        {"context": "interactive"}, {"context": None},
    ):
        with _running(**kwargs):
            creation.record_preview(kind="run_backtest", request={"symbol": "ETH"})
    with _running():
        creation.record_preview(kind="invalid", request={"p": float("nan")})
        creation.record_preview(kind="invalid", request={}, trials=-1)
    assert not _ledgers()


def test_parallel_retries_preserve_every_distinct_trial_once(forven_db: object) -> None:
    _task()

    def record(i: int) -> None:
        with _running():
            creation.record_preview(kind="optimize_strategy", request={"grid": i % 4}, trials=i + 1)

    with ThreadPoolExecutor(max_workers=6) as workers:
        list(workers.map(record, range(16)))
    assert creation.discovery_provenance("T801")["preview_trials"] == sum(range(13, 17))


def test_selection_date_is_monotone_across_tasks_intervals_and_completion(forven_db: object) -> None:
    _task(kind="challenge")
    _task("T802")
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    assert creation.observed_selection_end("T801") == start
    with _running():
        creation.record_selection_end("1h", "2023-12-18")
    assert creation.observed_selection_end("T801") == start

    def observe(hour: int) -> None:
        with _running():
            creation.record_selection_end("4h", (start + timedelta(hours=hour)).isoformat())

    with ThreadPoolExecutor(max_workers=6) as workers:
        list(workers.map(observe, reversed(range(0, 36, 4))))
    with _running():
        creation.record_selection_end("1h", "2024-01-02T12:00:00+03:00")
    with get_db() as conn:
        conn.execute("UPDATE agent_tasks SET status='done'")
    assert creation.observed_selection_end("T801") == start + timedelta(hours=36)
    assert creation.observed_selection_end("T802") is None
    assert creation.observed_selection_end(None) is None


def test_new_lead_cannot_drop_its_source_dates(forven_db: object) -> None:
    _task(kind="challenge")
    with get_db() as conn:
        conn.execute("UPDATE agent_tasks SET input_data=json_remove(input_data,'$.discovery.end_exclusive')")
    with pytest.raises(ValueError, match="last date"):
        creation.observed_selection_end("T801")
    with pytest.raises(ValueError, match="last date"):
        creation.discovery_provenance("T801")


def test_corrupt_selection_date_cannot_be_overwritten_by_a_shorter_preview(forven_db: object) -> None:
    _task()
    with _running():
        creation.record_selection_end("4h", "2024-10-14T20:00:00Z")
        with get_db() as conn:
            conn.execute("UPDATE kv SET value=? WHERE key LIKE 'forven:creation_selection_end:%'",
                         (json.dumps("bad clock"),))
        with pytest.raises(ValueError, match="last date"):
            creation.record_selection_end("1h", "2023-11-09")
        with pytest.raises(ValueError, match="last date"):
            creation.observed_selection_end("T801")


def test_preview_records_latest_measured_open_including_nested_metrics(forven_db: object) -> None:
    _task()
    with _running():
        creation.record_backtest_preview(
            kind="run_backtest", request={"timeframe": "4h", "end_date": "2024-01-31"},
            result={"end_date": "2024-01-15", "metrics": {"out_of_sample": {"end_date": "2024-01-16"}}},
        )
    assert creation.observed_selection_end("T801") == datetime(2024, 1, 16, 4, tzinfo=timezone.utc)


def test_preview_tools_count_valid_windows_and_local_grids_only(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _task()
    window = {"start_date": "2022-01-01", "end_date": "2023-01-01", "bars": 2191}
    family = {"asset": "ETH/USDT", "timeframe": "4h", "strategy_type": "ema_cross", "params": {}}
    saved = {"strategy_id": "S42", "dataset_id": "ETH/USDT-4h"}
    result = {**window, "metrics": {"total_trades": 12}}
    grid = {"n_trials": 9, "validated": False, "wfa_verdict": "FAIL", "best_params": {}, "best_fitness": -1.}
    monkeypatch.setattr("forven.strategies.candidate_checks.candidate_window", lambda *a, **k: dict(window))
    monkeypatch.setattr("forven.strategies.backtest.backtest_strategy", lambda **kw: result)
    monkeypatch.setattr("forven.strategies.optimizer.optimize_strategy", lambda **kw: grid)
    monkeypatch.setattr(tools, "_load_strategy_context", lambda sid: ({"symbol": "ETH/USDT", "timeframe": "4h"}, {}))
    monkeypatch.setattr(tools, "_persist_agent_backtest", lambda **kw: (False, None))
    monkeypatch.setattr(tools, "_check_backtesting_available", lambda: True)
    monkeypatch.setattr(tools, "_dataset_id_error", lambda _: None)
    client = SimpleNamespace(run_backtest=lambda **kw: result, run_optimization=lambda **kw: {"n_trials": 80})
    monkeypatch.setattr("forven.backtesting.get_client", lambda: client)

    with _running():
        assert "create_hypothesis first" in tools._tool_run_backtest(family)
        assert "create_hypothesis first" in tools._tool_optimize_strategy(saved)
        for name in ("forven_run_backtest", "forven_run_optimization", "forven_run_verdict", "forven_get_results"):
            assert "create_hypothesis first" in tools._tool_backtesting(name, saved)
        assert creation.discovery_provenance("T801") is None
        creation.declare_discovery_idea("T801", {
            "title": "Activity after a short-lived trend", "market_thesis": "The crossover predicts drift.",
            "mechanism": "Trade a crossover with medium lookback.", "source_type": "test",
            "target_assets": ["ETH/USDT"], "target_timeframes": ["4h"],
        })
        for _ in range(2):
            assert json.loads(tools._tool_run_backtest(family))["total_trades"] == 12
            assert json.loads(tools._tool_backtesting("forven_run_backtest", saved))["metrics"]["total_trades"] == 12
            assert not json.loads(tools._tool_optimize_strategy(saved))["validated"]
            assert json.loads(tools._tool_backtesting("forven_run_optimization", saved))["n_trials"] == 80
        other = {**family, "params": {"fast": 7}}
        result["end_date"] = "2024-01-01"
        assert "before independent confirmation" in tools._tool_run_backtest(other)
        result.update(window, status="pending")
        tools._tool_run_backtest(other)
        grid["status"] = "pending"
        tools._tool_optimize_strategy({**saved, "strategy_id": "S43"})
        grid["error"] = "missing data"
        assert "missing data" in tools._tool_optimize_strategy({**saved, "strategy_id": "S43"})
    assert creation.discovery_provenance("T801")["preview_trials"] == 1 + 1 + 9


def test_dsr_gate_explains_prior_preview_count(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.policy import _evaluate_gauntlet_gate
    from tests.test_harden_gates import _dsr_gate_cfg, _insert_gauntlet, _stub_gate_prereqs

    _stub_gate_prereqs(monkeypatch)
    with get_db() as conn:
        _insert_gauntlet(conn, "dsr-preview")
    monkeypatch.setattr("forven.gauntlet.deflated_sharpe.compute_strategy_dsr", lambda *a, **k: {
        "dsr": 0.42, "n_trials": 13, "n_trials_base": 10, "preview_trials": 3,
        "trials_source": "optimization+previews", "n_optimization_runs": 1,
    })
    passed, msg = _evaluate_gauntlet_gate("dsr-preview", _dsr_gate_cfg())
    assert not passed and "10 optimizer + 3 prior preview trials" in str(msg)


def test_expanded_assignment_freezes_horizon_and_counts_full_search(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.discovery import PANEL_VERSION
    from tests.test_strategy_creation import _idea_params

    monkeypatch.setattr("forven.system_pause.get_system_mode", lambda: "auto")
    _task(discovery={
        "kind": "challenge", "version": PANEL_VERSION, "mechanism_id": "funding_extreme_unwind_crowded_funding",
        "comparison_market": "SOL/USDT", "trials": 1, "horizon": 18, "timeframe": "4h",
        "end_exclusive": "2024-01-01T00:00:00+00:00",
    })
    with _running():
        target, peer, study = creation.paired_assignment("T801")
        assert study["horizon"] == 18 and study["trials"] == 140
        creation.declare_discovery_idea("T801", _idea_params(
            title="Fade after extreme funding", target_assets=[target], target_timeframes=["4h"], source_type="test",
        ))
        request = {"target": target, "peer": peer, "assigned_probe": study}
        assert creation.record_preview(kind="entry_filter", request=request, trials=2)
        with get_db() as conn:
            conn.execute("UPDATE agent_tasks SET input_data=json_set(input_data, '$.discovery.horizon', 6)")
        assert not creation.record_preview(kind="entry_filter", request=request, trials=2)
        assert creation.discovery_provenance("T801") == {**study, "preview_trials": 2}
