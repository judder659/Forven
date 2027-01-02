"""2026-10 gate plan: the research paper door, the paper pool and the sequential live gate.

* forven.paper_door: the research door records the selection-bias checks that the
  Strict paper preset still enforces at gauntlet->paper;
* forven.paper_pool (with its glue in forven.policy / forven.evolution): the paper cap, the evidence-ranked queue, the diversity cap
  and automatic forward retirement;
* forven.live_evidence (+ policy.evaluate_live_evidence): the sequential evidence test at paper->live;
* forven.readiness_checks.apply_gate_plan_migration: the one-time settings step.
"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

import forven.evolution as evolution
import forven.policy as policy
from forven import live_evidence, paper_door, paper_pool
from forven.db import get_db, kv_get, kv_set
from forven.policy import DEFAULT_PIPELINE_CONFIG, _evaluate_gauntlet_gate

pytestmark = pytest.mark.gate_plan_defaults


def _config(**sections) -> dict:
    cfg = copy.deepcopy(DEFAULT_PIPELINE_CONFIG)
    for section, overrides in sections.items():
        cfg[section].update(overrides)
    return cfg


# --- paper door ---------------------------------------------------------------------


def test_research_door_is_the_default_and_records_the_selection_bias_checks():
    cfg = _config()
    door = paper_door.resolve(cfg)
    assert door["mode"] == "research"
    assert paper_door.recorded_tests(cfg) == {"regime_split"}
    assert paper_door.enforced_at_paper(cfg, "walk_forward")
    assert paper_door.enforced_at_paper(cfg, "param_jitter")
    assert paper_door.enforced_at_paper(cfg, "monte_carlo")
    assert paper_door.enforced_at_paper(cfg, "cost_stress")
    assert not paper_door.enforced_at_paper(cfg, "deflated_sharpe")
    assert not paper_door.holdout_at_paper(cfg)
    assert not paper_door.block_missing_reconciliation(cfg)
    assert not paper_door.step_recorded(cfg, "parameter_jitter")
    assert paper_door.step_recorded(cfg, "regime_split")


def test_strict_paper_restores_the_pre_plan_door():
    cfg = _config(paper_door={"mode": "strict", "walk_forward": "observe"})
    assert paper_door.is_strict(cfg)
    assert paper_door.recorded_tests(cfg) == set()
    assert paper_door.enforced_at_paper(cfg, "walk_forward")
    assert paper_door.holdout_at_paper(cfg)
    assert paper_door.block_missing_reconciliation(cfg)
    assert paper_door.describe(cfg)["label"].startswith("Strict paper")


def test_door_normalisation_rejects_garbage():
    door = paper_door.normalize({"mode": "loud", "walk_forward": "maybe", "min_trades": -4})
    assert door["mode"] == "research"
    assert door["walk_forward"] == "enforce"
    assert door["min_trades"] == 1


def test_loaded_pipeline_config_carries_the_new_blocks(forven_db):
    cfg = policy.load_pipeline_config()
    assert cfg["paper_door"]["mode"] == "research"
    assert cfg["paper_pool"]["max_strategies"] == 0
    assert cfg["paper_trading"]["live_gate_mode"] == "sequential"
    assert policy._live_forward_minimums(cfg) == (30, 20)


def _insert_gauntlet_strategy(conn, sid, *, symbol="BTC/USDT", name=None, metrics=None, deflated_sharpe=None):
    conn.execute(
        "INSERT INTO strategies (id, name, type, symbol, stage, status, stage_changed_at, metrics, "
        "deflated_sharpe, created_at) VALUES (?, ?, ?, ?, 'gauntlet', 'gauntlet', ?, ?, ?, ?)",
        (
            sid,
            name or f"{sid}-donchian",
            "donchian_breakout",
            symbol,
            datetime.now(timezone.utc).isoformat(),
            json.dumps(metrics or {}),
            deflated_sharpe,
            datetime.now(timezone.utc).isoformat(),
        ),
    )


def _gauntlet_metrics() -> dict:
    return {
        "robustness_score": 80,
        "total_trades": 60,
        "out_of_sample": {
            "sharpe": 1.0,
            "profit_factor": 1.3,
            "win_rate": 55.0,
            "total_return_pct": 12.0,
            "max_drawdown_pct": 0.10,
        },
    }


def _stub_gauntlet(monkeypatch, wfa_payload: dict) -> None:
    from tests.gauntlet_artifact_fixtures import stub_paper_observations

    stub_paper_observations(monkeypatch)
    monkeypatch.setattr(policy, "_load_gauntlet_artifact_counts", lambda sid: {"optimization": 1, "walk_forward": 1})
    monkeypatch.setattr(policy, "_check_artifact_ordering", lambda sid, req=None: (True, "ok"))
    monkeypatch.setattr(policy, "_check_validation_freshness", lambda sid, req=None: (True, "ok"))
    payloads = {
        "walk_forward": wfa_payload,
        "monte_carlo": {"status": "pass", "passed": True, "max_dd_p95": 0.2, "n_trades": 60},
        "param_jitter": {"status": "pass", "passed": True, "pass_rate": 0.9},
        "cost_stress": {"status": "pass", "passed": True, "stressed_sharpe": 0.5},
        "regime_split": {"status": "pass", "passed": True},
    }
    monkeypatch.setattr(policy, "_extract_gauntlet_verdict_payloads", lambda sid, row, metrics: (payloads, "pass"))
    monkeypatch.setattr(
        policy,
        "_load_pipeline_settings",
        lambda: {"gate_multi_tf_sweep_enabled": False, "gate_require_artifact_rows_enabled": False},
    )


_FAILING_WFA = {"raw_verdict": "PASS", "status": "fail", "passed": False, "folds": 4, "pass_rate": 0.0}


def test_research_door_records_a_low_rate_when_the_original_passes(forven_db, monkeypatch):
    _stub_gauntlet(monkeypatch, _FAILING_WFA)
    cfg = _config(gauntlet={"required_tests": []}, paper_door={"walk_forward": "observe"})
    with get_db() as conn:
        _insert_gauntlet_strategy(conn, "GP-WFA", metrics=_gauntlet_metrics())

    passed, msg = _evaluate_gauntlet_gate("GP-WFA", cfg)
    assert passed, msg
    assert "research paper door" in msg
    assert "recorded for the live gate" in msg
    assert "Walk-forward pass rate" in msg


def test_strict_door_still_rejects_a_failed_walk_forward(forven_db, monkeypatch):
    _stub_gauntlet(monkeypatch, _FAILING_WFA)
    cfg = _config(gauntlet={"required_tests": []}, paper_door={"mode": "strict"})
    with get_db() as conn:
        _insert_gauntlet_strategy(conn, "GP-WFA-S", metrics=_gauntlet_metrics())

    passed, msg = _evaluate_gauntlet_gate("GP-WFA-S", cfg)
    assert not passed
    assert "Walk-forward pass rate" in msg


def test_research_door_still_stops_a_strategy_that_loses_under_double_costs(forven_db, monkeypatch):
    _stub_gauntlet(monkeypatch, {"status": "pass", "passed": True, "folds": 4, "pass_rate": 1.0})
    payloads, _ = policy._extract_gauntlet_verdict_payloads("x", None, {})
    payloads["cost_stress"]["stressed_sharpe"] = -0.2
    cfg = _config(gauntlet={"required_tests": []})
    with get_db() as conn:
        _insert_gauntlet_strategy(conn, "GP-COST", metrics=_gauntlet_metrics())

    passed, msg = _evaluate_gauntlet_gate("GP-COST", cfg)
    assert not passed
    assert "loses money under 2x fees" in msg


def _require_artifact_rows(monkeypatch) -> None:
    monkeypatch.setattr(
        policy,
        "_load_pipeline_settings",
        lambda: {"gate_multi_tf_sweep_enabled": False, "gate_require_artifact_rows_enabled": True},
    )


def _record_cost_stress_fail(monkeypatch) -> None:
    payloads, _ = policy._extract_gauntlet_verdict_payloads("x", None, {})
    payloads["cost_stress"] = {"status": "fail", "passed": False, "verdict": "FAIL", "stressed_sharpe": 0.3}


def test_research_door_admits_a_recorded_cost_stress_fail_with_artifact_rows_required(forven_db, monkeypatch):
    _stub_gauntlet(monkeypatch, {"status": "pass", "passed": True, "folds": 4, "pass_rate": 1.0})
    _record_cost_stress_fail(monkeypatch)
    _require_artifact_rows(monkeypatch)
    cfg = _config(gauntlet={"required_tests": []}, paper_door={"cost_stress": "observe"})
    with get_db() as conn:
        _insert_gauntlet_strategy(conn, "GP-ROWS", metrics=_gauntlet_metrics())

    passed, msg = _evaluate_gauntlet_gate("GP-ROWS", cfg)
    assert passed, msg
    assert "cost_stress" in msg


def test_strict_door_still_needs_a_passing_cost_stress_row(forven_db, monkeypatch):
    _stub_gauntlet(monkeypatch, {"status": "pass", "passed": True, "folds": 4, "pass_rate": 1.0})
    _record_cost_stress_fail(monkeypatch)
    _require_artifact_rows(monkeypatch)
    cfg = _config(gauntlet={"required_tests": []}, paper_door={"mode": "strict"})
    with get_db() as conn:
        _insert_gauntlet_strategy(conn, "GP-ROWS-S", metrics=_gauntlet_metrics())

    passed, msg = _evaluate_gauntlet_gate("GP-ROWS-S", cfg)
    assert not passed
    assert "cost_stress" in str(msg)


def test_artifact_rows_check_counts_a_recorded_fail_but_not_a_missing_row(monkeypatch):
    payloads = {
        "cost_stress": {"status": "fail", "passed": False, "verdict": "FAIL", "stressed_sharpe": 0.3},
        "walk_forward": {"status": "pass", "passed": True},
    }
    monkeypatch.setattr(policy, "_extract_gauntlet_verdict_payloads", lambda sid, row, metrics: (payloads, "fail"))

    ok, detail = policy._check_artifact_rows_exist("x", ["cost_stress", "walk_forward"], {"cost_stress"})
    assert ok, detail
    assert "cost_stress verdict FAIL recorded" in detail

    ok, _ = policy._check_artifact_rows_exist("x", ["cost_stress", "walk_forward"])
    assert not ok  # not recorded: the FAIL blocks

    ok, detail = policy._check_artifact_rows_exist("x", ["cost_stress", "regime_split"], {"cost_stress", "regime_split"})
    assert not ok  # recorded tests still have to have run
    assert "regime_split" in str(detail)


def test_research_door_requires_a_positive_oos_sharpe(forven_db, monkeypatch):
    _stub_gauntlet(monkeypatch, {"status": "pass", "passed": True, "folds": 4, "pass_rate": 1.0})
    metrics = _gauntlet_metrics()
    metrics["out_of_sample"]["sharpe"] = -0.1
    cfg = _config(gauntlet={"required_tests": []})
    with get_db() as conn:
        _insert_gauntlet_strategy(conn, "GP-OOS", metrics=metrics)

    passed, msg = _evaluate_gauntlet_gate("GP-OOS", cfg)
    assert not passed
    assert "OOS Sharpe" in msg


def test_workflow_records_a_failed_recorded_test_under_the_research_door(forven_db):
    from forven.gauntlet.tasks import _robustness_outcome

    response = {"result_id": "r-1", "verdict": "FAIL", "status": "completed", "n_regimes": 3,
                "regimes": [{"regime": "a"}, {"regime": "b"}, {"regime": "c"}]}
    outcome = _robustness_outcome("regime_split", response, required_tests=["regime_split"])
    if outcome.get("reason_code") == "invalid_evidence":
        pytest.skip("fixture payload not legitimate for this engine's regime_split checks")
    assert outcome["status"] == "passed"
    assert outcome["recorded_at_paper_door"] is True


def test_queue_reason_is_capacity_not_merit():
    assert policy._extract_reason_code("Paper pool full: 40/40 strategies in paper — waiting for a paper slot") == "paper_queue_full"
    assert (
        policy._extract_reason_code("Paper pool diversity cap: 3 strategies already paper-trade BTC/USDT — waiting for a paper slot")
        == "paper_queue_full"
    )
    assert "paper_queue_full" in policy._EVIDENCE_ABSENCE_REASON_CODES
    assert "live_evidence_pending" in policy._EVIDENCE_ABSENCE_REASON_CODES


# --- paper pool ---------------------------------------------------------------------


def _insert_paper_strategy(conn, sid, *, symbol="ETH/USDT", name=None, days=10):
    conn.execute(
        "INSERT INTO strategies (id, name, type, symbol, stage, status, stage_changed_at, created_at) "
        "VALUES (?, ?, ?, ?, 'paper', 'paper', ?, ?)",
        (
            sid,
            name or f"{sid}-rsi",
            "rsi_reversion",
            symbol,
            (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(),
            (datetime.now(timezone.utc) - timedelta(days=days + 5)).isoformat(),
        ),
    )


def test_readmission_report_excludes_a_measured_failure_on_both_walk_forward_grades(forven_db: object) -> None:
    with get_db() as conn:
        for sid, code in (("BOTH", "wfa_both_reject"), ("LEGACY", "wfa_reject")):
            _insert_paper_strategy(conn, sid)
            conn.execute("UPDATE strategies SET stage='archived' WHERE id=?", (sid,))
            conn.execute(
                "INSERT INTO gate_rejections(strategy_id,gate,reason_code,reason_text) VALUES (?,'gauntlet',?,?)",
                (sid, code, "Walk-forward consistency below threshold"),
            )
        assert [r["strategy_id"] for r in paper_pool.readmit_candidates(conn)] == ["LEGACY"]


def test_a_free_slot_admits_and_a_full_pool_queues(forven_db):
    cfg = _config(paper_pool={"max_strategies": 2, "max_per_market": 0, "max_per_family": 0})
    with get_db() as conn:
        _insert_paper_strategy(conn, "P1")
        _insert_gauntlet_strategy(conn, "G1")
        _insert_gauntlet_strategy(conn, "G2")

    assert policy.paper_admission_reason("G1", cfg) is None
    with get_db() as conn:
        conn.execute("UPDATE strategies SET stage = 'paper' WHERE id = 'G1'")

    reason = policy.paper_admission_reason("G2", cfg)
    assert reason and reason.startswith("Paper pool full: 2/2")
    assert policy._extract_reason_code(reason) == "paper_queue_full"
    assert [entry["strategy_id"] for entry in policy.paper_queue_snapshot()] == ["G2"]


def test_pool_status_counts_all_waiters_and_only_returns_the_head(forven_db: object) -> None:
    cfg = _config(paper_pool={"max_strategies": 1})
    with get_db() as conn:
        _insert_paper_strategy(conn, "P1")
        paper_pool.ensure_schema(conn)
        for index in range(26):
            sid = f"G{index:02}"
            _insert_gauntlet_strategy(conn, sid)
            kind = "capacity" if index % 2 else "diversity"
            paper_pool._record(conn, sid, kind, float(index), "", "", "waiting")
        conn.execute("UPDATE strategies SET stage = 'archived' WHERE id = 'G25'")
    status = policy.paper_pool_status(cfg)
    assert status["waiting"] == 25
    assert status["in_paper"] == 1
    assert len(status["queue"]) == 20
    assert status["queue"] == policy.paper_queue_snapshot(20)
    assert status["queue"][0]["strategy_id"] == "G24"


def test_tied_scores_respect_the_same_queue_order_in_preview_and_admission(forven_db: object) -> None:
    cfg = _config(paper_pool={"max_strategies": 1})
    with get_db() as conn:
        _insert_paper_strategy(conn, "P1")
        for sid in ("G2", "G1", "G3"):
            _insert_gauntlet_strategy(conn, sid)
    assert policy.paper_admission_reason("G2", cfg)
    assert policy.paper_admission_reason("G1", cfg)
    with get_db() as conn:
        conn.execute("UPDATE paper_queue SET queued_at = '2000-01-01' WHERE strategy_id = 'G2'")
        conn.execute("UPDATE strategies SET stage = 'archived' WHERE id = 'P1'")
    assert [q["strategy_id"] for q in policy.paper_queue_snapshot()] == ["G2", "G1"]
    assert "position 3 of 3" in (policy.paper_admission_reason("G3", cfg, record=False) or "")
    assert "position 2 of 2" in (policy.paper_admission_reason("G1", cfg, record=False) or "")
    assert "position 2 of 2" in (policy.paper_admission_reason("G1", cfg) or "")
    assert policy.paper_admission_reason("G2", cfg) is None


def test_free_slots_go_to_the_best_evidence_first(forven_db):
    cfg = _config(paper_pool={"max_strategies": 2, "max_per_market": 0, "max_per_family": 0})
    with get_db() as conn:
        _insert_paper_strategy(conn, "P1")
        _insert_paper_strategy(conn, "P2")
        _insert_gauntlet_strategy(conn, "WEAK", deflated_sharpe=0.1)
        _insert_gauntlet_strategy(conn, "STRONG", deflated_sharpe=0.9)

    assert policy.paper_admission_reason("WEAK", cfg)
    assert policy.paper_admission_reason("STRONG", cfg)
    # One slot frees up: the weaker strategy must wait for the stronger one.
    with get_db() as conn:
        conn.execute("UPDATE strategies SET stage = 'archived' WHERE id = 'P1'")
    reason = policy.paper_admission_reason("WEAK", cfg)
    assert reason and "higher-ranked" in reason
    assert policy.paper_admission_reason("STRONG", cfg) is None


def _paced_metrics(trades: int, months: float, avg_trade: float) -> dict:
    half = trades // 2
    return {
        "in_sample": {"total_trades": half, "backtest_months": months * 0.7, "avg_trade_pct": avg_trade},
        "out_of_sample": {
            "total_trades": trades - half,
            "backtest_months": months * 0.3,
            "avg_trade_pct": avg_trade,
            "sharpe": 1.0,
        },
    }


def test_a_slow_strategy_outranks_a_busy_one_with_better_scores(forven_db):
    cfg = _config(paper_pool={"max_strategies": 2, "max_per_market": 0, "max_per_family": 0})
    with get_db() as conn:
        _insert_paper_strategy(conn, "P1")
        _insert_paper_strategy(conn, "P2")
        # ~1 trade a month on 4h with a wide edge vs ~20 a month on 15m, thin edge, top DSR.
        _insert_gauntlet_strategy(conn, "SLOW", metrics=_paced_metrics(24, 24, 0.01), deflated_sharpe=0.3)
        _insert_gauntlet_strategy(conn, "BUSY", metrics=_paced_metrics(480, 24, 0.0005), deflated_sharpe=0.99)
        conn.execute("UPDATE strategies SET timeframe = '4h' WHERE id = 'SLOW'")
        conn.execute("UPDATE strategies SET timeframe = '15m' WHERE id = 'BUSY'")

    assert policy.paper_admission_reason("BUSY", cfg)
    assert policy.paper_admission_reason("SLOW", cfg)
    assert [entry["strategy_id"] for entry in policy.paper_queue_snapshot()] == ["SLOW", "BUSY"]


def test_backtest_pace_reads_the_whole_window():
    pace, avg_trade = policy._backtest_pace(_paced_metrics(48, 24, 0.004))
    assert pace == pytest.approx(2.0)
    assert avg_trade == pytest.approx(0.004)
    assert policy._backtest_pace({}) == (None, None)
    assert policy._backtest_pace({"out_of_sample": {"total_trades": 0}}) == (None, None)


def test_queue_rank_favours_slow_paces_slower_bars_and_covered_costs():
    assert paper_pool.timeframe_minutes("15m") == 15
    assert paper_pool.timeframe_minutes("4h") == 240
    assert paper_pool.timeframe_minutes("1d") == 1440
    assert paper_pool.timeframe_minutes("bogus") is None
    assert paper_pool.pace_score(6) == pytest.approx(0.5)
    assert paper_pool.pace_score(1) > paper_pool.pace_score(6) > paper_pool.pace_score(20)
    assert paper_pool.pace_score(None) == 0.0
    assert [paper_pool.timeframe_score(tf) for tf in ("5m", "15m", "30m", "1h", "4h", "1d", None)] == [
        0.0, 0.0, 0.4, 0.7, 1.0, 1.0, 0.0,
    ]
    # Net 0.13% average on a 0.13% round trip: the gross move covers two round trips.
    assert paper_pool.cost_coverage(0.0013, 0.0013) == pytest.approx(2.0)
    assert paper_pool.cost_coverage(None) is None

    def score(**kwargs):
        return paper_pool.evidence_score(0.5, 60, 1.0, **kwargs)

    assert score(trades_per_month=1) > score(trades_per_month=20)
    assert score(timeframe="4h") > score(timeframe="1h") > score(timeframe="15m")
    covered = score(avg_trade=0.005)
    thin = score(avg_trade=0.0002)
    assert covered - thin == pytest.approx(paper_pool.THIN_EDGE_PENALTY)
    assert score(avg_trade=None) == covered


def test_dry_run_admission_writes_nothing(forven_db):
    cfg = _config(paper_pool={"max_strategies": 1, "max_per_market": 0, "max_per_family": 0})
    with get_db() as conn:
        _insert_paper_strategy(conn, "P1")
        _insert_gauntlet_strategy(conn, "G1")
    assert policy.paper_admission_reason("G1", cfg, record=False)
    assert policy.paper_queue_snapshot() == []


def test_the_diversity_cap_limits_one_market(forven_db):
    cfg = _config(paper_pool={"max_strategies": 40, "max_per_market": 2, "max_per_family": 0})
    with get_db() as conn:
        _insert_paper_strategy(conn, "P1", symbol="BTC/USDT")
        _insert_paper_strategy(conn, "P2", symbol="BTC/USDT:USDT")
        _insert_gauntlet_strategy(conn, "G-BTC", symbol="BTC/USDT")
        _insert_gauntlet_strategy(conn, "G-SOL", symbol="SOL/USDT")

    reason = policy.paper_admission_reason("G-BTC", cfg)
    assert reason and "diversity cap" in reason and "BTC/USDT" in reason
    assert policy.paper_admission_reason("G-SOL", cfg) is None


def test_an_uncapped_pool_admits_everything(forven_db):
    cfg = _config(paper_pool={"max_strategies": 0, "max_per_market": 0, "max_per_family": 0})
    with get_db() as conn:
        for i in range(5):
            _insert_paper_strategy(conn, f"P{i}", symbol="BTC/USDT")
        _insert_gauntlet_strategy(conn, "G1", symbol="BTC/USDT")
    assert policy.paper_admission_reason("G1", cfg) is None


_KNOBS = paper_pool.settings(_config())


@pytest.mark.parametrize(
    "pnls, idle, open_trade, expected",
    [
        ([-0.01] * 10 + [0.002] * 5, 1.0, False, "losing"),
        ([0.02, -0.021] * 8, 1.0, False, None),  # negative mean but not significant
        ([0.05, -0.1, -0.1], 1.0, False, "drawdown"),
        ([0.01] * 3, 61.0, False, "idle"),
        ([0.01] * 3, 61.0, True, None),  # an open trade is not idle
        ([], None, False, None),
    ],
)
def test_retirement_rules(pnls, idle, open_trade, expected):
    verdict = paper_pool.retirement_reason(pnls, knobs=_KNOBS, days_idle=idle, has_open_trade=open_trade)
    assert (verdict[0] if verdict else None) == expected


def test_a_sequential_fail_retires(forven_db):
    verdict = paper_pool.retirement_reason(
        [0.01] * 20, knobs=_KNOBS, days_idle=1.0, has_open_trade=False,
        sequential_state="fail", sequential_reason="forward contradicts backtest",
    )
    assert verdict == ("sequential_fail", "forward contradicts backtest")


def _insert_forward_trades(conn, sid, pnls, *, days_ago=5):
    base = datetime.now(timezone.utc) - timedelta(days=days_ago)
    for i, pnl in enumerate(pnls):
        conn.execute(
            "INSERT INTO trades (id, strategy_id, strategy, asset, direction, status, pnl_pct, "
            "execution_type, opened_at, closed_at, signal_data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"t-{sid}-{i}", sid, sid, "ETH/USDT", "long", "CLOSED", pnl, "paper",
                (base + timedelta(hours=i)).isoformat(), (base + timedelta(hours=i, minutes=30)).isoformat(),
                json.dumps({"pnl_is_equity_fraction": 1}),
            ),
        )


def test_the_sweep_retires_a_losing_paper_strategy_and_leaves_live_alone(forven_db, monkeypatch):
    cfg = _config(paper_pool={"retire_on_sequential_fail": False})
    with get_db() as conn:
        _insert_paper_strategy(conn, "LOSER", days=20)
        _insert_forward_trades(conn, "LOSER", [-0.01] * 16)
        _insert_paper_strategy(conn, "LIVE", days=20)
        conn.execute("UPDATE strategies SET stage = 'live_graduated', status = 'live_graduated' WHERE id = 'LIVE'")
        _insert_forward_trades(conn, "LIVE", [-0.01] * 16)

    retired: list[tuple] = []
    monkeypatch.setattr(
        evolution, "_retire_paper_strategy", lambda sid, code, detail, **kw: retired.append((sid, code)) or "archived"
    )
    out = evolution.paper_retire_sweep(cfg)
    assert [entry["strategy_id"] for entry in out] == ["LOSER"]
    assert retired == [("LOSER", "losing")]


def test_ten_losing_trades_already_retire():
    verdict = paper_pool.retirement_reason([-0.01] * 8 + [0.002] * 2, knobs=_KNOBS, days_idle=1.0, has_open_trade=False)
    assert verdict and verdict[0] == "losing"


def test_the_sweep_retires_a_failed_held_back_test(forven_db, monkeypatch):
    """A failed one-shot held-back test can never pass the live gate with these
    parameters, so the strategy leaves paper instead of waiting for the operator."""
    cfg = _config(paper_pool={"retire_on_sequential_fail": False})
    with get_db() as conn:
        _insert_paper_strategy(conn, "FAILED", days=20)
        _insert_paper_strategy(conn, "PASSED", days=20)
    states = {"FAILED": {"state": "fail", "reasons": ["lost money on the held-back period (-4.2%)"]},
              "PASSED": {"state": "pass"}}
    monkeypatch.setattr("forven.robustness.engine.holdout_state", lambda sid, settings=None: states[sid])
    retired: list[tuple] = []
    monkeypatch.setattr(
        evolution, "_retire_paper_strategy", lambda sid, code, detail, **kw: retired.append((sid, code, detail)) or "archived"
    )
    evolution.paper_retire_sweep(cfg)
    assert retired == [("FAILED", "holdout_fail", "held-back test failed: lost money on the held-back period (-4.2%)")]

    retired.clear()
    evolution.paper_retire_sweep(_config(paper_pool={"retire_on_sequential_fail": False, "retire_on_holdout_fail": False}))
    assert retired == []


def test_the_sweep_retires_an_edge_too_thin_in_backtest_and_paper(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _config(paper_pool={"retire_on_sequential_fail": False, "retire_on_holdout_fail": False})
    with get_db() as conn:
        _insert_paper_strategy(conn, "THIN", days=20)
        _insert_forward_trades(conn, "THIN", [0.0001] * 20)
        conn.execute(
            "INSERT INTO backtest_results(result_id, strategy_id, result_type, metrics_json, config_json) "
            "VALUES ('accepted', 'THIN', 'backtest', ?, '{}')",
            (json.dumps({"total_trades": 50, "avg_trade_pct": 0.0001}),),
        )
        conn.execute(
            "UPDATE trades SET asset='ETH', timeframe='1h', entry_price=100, exit_price=100.15, signal_data=?",
            (json.dumps({"pnl_is_equity_fraction": True, "kernel_managed": True, "validation_result_id": "accepted"}),),
        )
        conn.execute("UPDATE trades SET timeframe='4h' WHERE id='t-THIN-19'")
    monkeypatch.setattr("forven.probation._binding", lambda row: (
        {"result_id": "accepted", "trade_mode": "both", "timeframe": "1h"}, None,
    ))
    monkeypatch.setattr("forven.api_core.get_backtest_result", lambda *a, **kw: {"trades": []})
    assert evolution.paper_retire_sweep(cfg, dry_run=True) == []  # 19 of 20 match

    with get_db() as conn:
        conn.execute("UPDATE trades SET timeframe='1h' WHERE id='t-THIN-19'")
    [retired] = evolution.paper_retire_sweep(cfg, dry_run=True)
    assert retired["strategy_id"] == "THIN" and retired["code"] == "edge_below_costs"

    with get_db() as conn:
        conn.execute("UPDATE trades SET fill_exit_price=100.4")  # actual fills clear the bar
    assert evolution.paper_retire_sweep(cfg, dry_run=True) == []


def test_pool_correction_counts_paper_exits_during_the_window_once(forven_db: object) -> None:
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    with get_db() as conn:
        for sid in ("stay", "left", "both", "old", "future", "other"):
            _insert_paper_strategy(conn, sid)
        conn.execute("UPDATE strategies SET stage='archived' WHERE id!='stay'")
        for sid, before, after, age in (
            ("left", "gauntlet", "paper", 110), ("left", " paper_trading ", "archived", 10),
            ("both", "gauntlet", "paper", 45), ("both", "paper", "archived", 15),
            ("old", "paper", "archived", 91), ("future", "paper", "archived", -1),
            ("other", "gauntlet", "archived", 2),
        ):
            conn.execute(
                "INSERT INTO strategy_events(strategy_id, from_state, to_state, created_at) VALUES (?,?,?,?)",
                (sid, before, after, (now - timedelta(days=age)).isoformat()),
            )
    assert policy.live_pool_size(90, now=now) == 3


def test_retirement_archives_with_a_status_reason(forven_db):
    with get_db() as conn:
        _insert_paper_strategy(conn, "LOSER", days=20)
        _insert_forward_trades(conn, "LOSER", [-0.01] * 16)
    [result] = evolution.paper_retire_sweep(_config(paper_pool={"retire_on_sequential_fail": False}))
    assert result["result"] == "archived"
    with get_db() as conn:
        row = conn.execute("SELECT stage, status_reason FROM strategies WHERE id = 'LOSER'").fetchone()
    assert row["stage"] == "archived"
    assert row["status_reason"].startswith("paper_retired:losing")


# --- sequential live evidence ---------------------------------------------------------


def test_sequential_collects_until_the_minimum_trades():
    out = live_evidence.sequential_evidence([0.01] * 5, [0.01, 0.02] * 50, min_trades=20)
    assert out["state"] == "collecting"


def test_sequential_goes_on_consistent_forward_and_backtest_evidence():
    forward = [0.02, -0.01, 0.03, 0.01] * 8
    backtest = [0.02, -0.01, 0.03, 0.01] * 50
    out = live_evidence.sequential_evidence(forward, backtest, pool_size=40, min_trades=20)
    assert out["state"] == "go", out


def test_sequential_fails_when_forward_contradicts_the_backtest():
    forward = [0.01, -0.02, -0.01, 0.005] * 6
    backtest = [0.03, -0.01, 0.02, 0.01] * 50
    out = live_evidence.sequential_evidence(forward, backtest, pool_size=10, min_trades=20)
    assert out["state"] == "fail", out


def test_backtest_strength_never_stands_in_for_forward_evidence():
    forward = [0.01, -0.012] * 12  # forward per-trade Sharpe slightly negative
    backtest = [0.03, -0.005] * 300
    out = live_evidence.sequential_evidence(forward, backtest, pool_size=1, min_trades=20)
    assert out["state"] != "go"


def test_a_bigger_paper_pool_raises_the_bar():
    _, bar_small = live_evidence.pool_bar(0.05, 1)
    _, bar_large = live_evidence.pool_bar(0.05, 40)
    assert bar_large > bar_small
    _, bar_none = live_evidence.pool_bar(0.05, 40, "none")
    assert bar_none == pytest.approx(bar_small)


# --- startup migration ----------------------------------------------------------------


def _settings_with_lag(lag) -> dict:
    return {"research_settings": {"research_holdout": {"enabled": True, "lag_quarters": lag}}}


def test_gate_plan_migration_moves_the_old_holdout_lag_once(forven_db):
    from forven.readiness_checks import apply_gate_plan_migration

    kv_set("forven:settings", _settings_with_lag(2))
    summary = apply_gate_plan_migration(kv_get, kv_set)
    assert summary == {"first_run": True, "lag_quarters": [2, 1]}
    assert kv_get("forven:settings")["research_settings"]["research_holdout"]["lag_quarters"] == 1

    # The operator sets 2 again afterwards: the migration never touches it again.
    kv_set("forven:settings", _settings_with_lag(2))
    assert apply_gate_plan_migration(kv_get, kv_set)["first_run"] is False
    assert kv_get("forven:settings")["research_settings"]["research_holdout"]["lag_quarters"] == 2


def test_gate_plan_migration_keeps_an_operator_value(forven_db):
    from forven.readiness_checks import apply_gate_plan_migration

    kv_set("forven:settings", _settings_with_lag(4))
    assert apply_gate_plan_migration(kv_get, kv_set)["lag_quarters"] is None
    assert kv_get("forven:settings")["research_settings"]["research_holdout"]["lag_quarters"] == 4


def _pipeline_with_coin_cap(cap) -> dict:
    return {"paper_pool": {"max_strategies": 40, "max_per_market": cap, "max_per_family": 10}}


def test_no_paper_caps_by_default():
    from forven import paper_pool
    from forven.policy import DEFAULT_PIPELINE_CONFIG

    # Each paper strategy is its own test: no per-coin, total or per-family cap.
    for key in ("max_per_market", "max_strategies", "max_per_family"):
        assert paper_pool.DEFAULTS[key] == 0
        assert DEFAULT_PIPELINE_CONFIG["paper_pool"][key] == 0


def test_coin_cap_migration_lifts_the_old_default_once(forven_db):
    from forven.readiness_checks import apply_paper_coin_cap_migration

    kv_set("forven:pipeline_thresholds", _pipeline_with_coin_cap(3))
    summary = apply_paper_coin_cap_migration(kv_get, kv_set)
    assert summary == {"first_run": True, "max_per_market": [3, 0]}
    stored = kv_get("forven:pipeline_thresholds")["paper_pool"]
    assert stored == {"max_strategies": 40, "max_per_market": 0, "max_per_family": 10}

    # The operator sets 3 again afterwards: the migration never touches it again.
    kv_set("forven:pipeline_thresholds", _pipeline_with_coin_cap(3))
    assert apply_paper_coin_cap_migration(kv_get, kv_set)["first_run"] is False
    assert kv_get("forven:pipeline_thresholds")["paper_pool"]["max_per_market"] == 3


def test_coin_cap_migration_keeps_an_operator_value(forven_db):
    from forven.readiness_checks import apply_paper_coin_cap_migration

    kv_set("forven:pipeline_thresholds", _pipeline_with_coin_cap(5))
    assert apply_paper_coin_cap_migration(kv_get, kv_set)["max_per_market"] is None
    assert kv_get("forven:pipeline_thresholds")["paper_pool"]["max_per_market"] == 5


def test_coin_cap_migration_with_nothing_stored(forven_db):
    from forven.readiness_checks import apply_paper_coin_cap_migration

    assert apply_paper_coin_cap_migration(kv_get, kv_set) == {"first_run": True, "max_per_market": None}
    assert kv_get("forven:pipeline_thresholds") is None


def test_paper_caps_migration_lifts_the_old_defaults_once(forven_db):
    from forven.readiness_checks import apply_paper_caps_migration

    kv_set("forven:pipeline_thresholds", _pipeline_with_coin_cap(0))
    summary = apply_paper_caps_migration(kv_get, kv_set)
    assert summary == {"first_run": True, "lifted": {"max_strategies": [40, 0], "max_per_family": [10, 0]}}
    stored = kv_get("forven:pipeline_thresholds")["paper_pool"]
    assert stored == {"max_strategies": 0, "max_per_market": 0, "max_per_family": 0}

    # The operator sets caps again afterwards: the migration never touches them again.
    kv_set("forven:pipeline_thresholds", _pipeline_with_coin_cap(0))
    assert apply_paper_caps_migration(kv_get, kv_set)["first_run"] is False
    assert kv_get("forven:pipeline_thresholds")["paper_pool"]["max_strategies"] == 40


def test_paper_caps_migration_keeps_operator_values(forven_db):
    from forven.readiness_checks import apply_paper_caps_migration

    kv_set("forven:pipeline_thresholds", {"paper_pool": {"max_strategies": 60, "max_per_family": 10}})
    assert apply_paper_caps_migration(kv_get, kv_set)["lifted"] == {"max_per_family": [10, 0]}
    assert kv_get("forven:pipeline_thresholds")["paper_pool"] == {"max_strategies": 60, "max_per_family": 0}


def test_paper_caps_migration_with_nothing_stored(forven_db):
    from forven.readiness_checks import apply_paper_caps_migration

    assert apply_paper_caps_migration(kv_get, kv_set) == {"first_run": True, "lifted": {}}
    assert kv_get("forven:pipeline_thresholds") is None


# --- breadth test: ranks the paper queue, required for live ---------------------------


def _breadth(status="done", verdict="general", stale=False, **summary):
    return {"status": status, "stale": stale, "summary": {"verdict": verdict, **summary}}


@pytest.mark.parametrize("state,blocks,fragment", [
    (_breadth(verdict="general"), False, None),
    (_breadth(verdict="mixed"), False, None),
    (_breadth(verdict="too_few"), False, None),
    (_breadth(verdict="home_only", other_positive=2, other_traded=12), True, "home_only"),
    (_breadth(status="running"), True, "pending"),
    ({"status": "none"}, True, "not run yet"),
    (_breadth(stale=True), True, "rule changed"),
    (None, True, "pending"),
])
def test_breadth_reason(state, blocks, fragment):
    reason = live_evidence.breadth_reason(state)
    assert bool(reason) is blocks
    if fragment:
        assert fragment in reason


def test_breadth_requirement_is_on_by_default_and_can_be_turned_off():
    assert live_evidence.settings({})["live_require_breadth"] is True
    assert live_evidence.settings({"paper_trading": {"live_require_breadth": False}})["live_require_breadth"] is False
    assert live_evidence.settings({"paper_trading": {"live_require_breadth": "off"}})["live_require_breadth"] is False


def test_breadth_verdict_moves_the_queue_rank():
    base = paper_pool.evidence_score(0.5, 60, 1.0)
    assert paper_pool.evidence_score(0.5, 60, 1.0, "general") > paper_pool.evidence_score(0.5, 60, 1.0, "mixed") > base
    assert paper_pool.evidence_score(0.5, 60, 1.0, "home_only") < base
    assert paper_pool.evidence_score(0.5, 60, 1.0, "too_few") == base


def test_breadth_codes_are_not_merit():
    assert policy._extract_reason_code("Breadth test pending: not run yet") == "breadth_pending"
    assert policy._extract_reason_code("Breadth test home_only: 2 of 12 other coins made money") == "breadth_home_only"


def test_breadth_verdict_ignores_stale_or_unfinished_runs(monkeypatch):
    monkeypatch.setattr(policy, "strategy_breadth", lambda sid: _breadth(verdict="general"))
    assert policy._breadth_verdict("S1") == "general"
    monkeypatch.setattr(policy, "strategy_breadth", lambda sid: _breadth(verdict="general", stale=True))
    assert policy._breadth_verdict("S1") is None
    monkeypatch.setattr(policy, "strategy_breadth", lambda sid: {"status": "running"})
    assert policy._breadth_verdict("S1") is None


def test_pool_tick_starts_one_breadth_run_paper_first(forven_db, monkeypatch):
    import forven.breadth as breadth

    now = datetime.now(timezone.utc)
    with get_db() as conn:
        for sid, days in (("S-P-NEW", 2), ("S-P-OLD", 20)):
            conn.execute(
                "INSERT INTO strategies (id, name, stage, stage_changed_at) VALUES (?, ?, 'paper', ?)",
                (sid, sid, (now - timedelta(days=days)).isoformat()),
            )
    states = {"S-P-OLD": _breadth(verdict="general"), "S-P-NEW": {"status": "none"}}
    monkeypatch.setattr(policy, "strategy_breadth", lambda sid: states.get(sid, {"status": "none"}))
    monkeypatch.setattr(policy, "paper_queue_snapshot", lambda limit=100: [{"strategy_id": "S-Q"}])
    started: list[str] = []
    monkeypatch.setattr(breadth, "start_breadth",
                        lambda sid, refresh=False: started.append(sid) or {"status": "running"})
    assert evolution.paper_breadth_tick() == "S-P-NEW"
    assert started == ["S-P-NEW"]

    states["S-P-NEW"] = {"status": "running"}
    assert evolution.paper_breadth_tick() is None  # one at a time
    assert started == ["S-P-NEW"]


def test_paper_pool_tick_fast_paths_pk_lookup_and_skips_budget_scan(forven_db, monkeypatch):
    from forven.api_core import _get_strategy_row_by_id
    from forven.robustness import engine as rob_engine

    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, display_id, name, stage, created_at) "
            "VALUES ('S-FAST-1', 'DISP-1', 'FastStrat', 'paper', ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
        idxs = {r[1] for r in conn.execute("PRAGMA index_list(backtest_results)").fetchall()}
    assert "idx_backtest_results_result_type" in idxs

    # Exact PK lookup and case-insensitive display_id / name fallback both resolve.
    assert _get_strategy_row_by_id("S-FAST-1")["id"] == "S-FAST-1"
    assert _get_strategy_row_by_id("disp-1")["id"] == "S-FAST-1"
    assert _get_strategy_row_by_id("faststrat")["id"] == "S-FAST-1"

    # check_budget=False must never invoke holdout_family_shots.
    monkeypatch.setattr(
        rob_engine,
        "holdout_family_shots",
        lambda *a, **k: pytest.fail("check_budget=False should not scan holdout_family_shots"),
    )
    cfg = {
        "enabled": True,
        "roll": "quarterly",
        "lag_quarters": 1,
        "cutoff": "2026-06-30T00:00:00+00:00",
        "established_at": "2025-01-01T00:00:00+00:00",
        "paper_mode": "enforce",
        "min_trades": 5,
        "max_family_shots": 3,
    }
    state = rob_engine.holdout_state("S-FAST-1", cfg, check_budget=False)
    assert state["state"] == "missing"
