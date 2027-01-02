"""Live probation: short paper confirmation, real money at a fraction of size, earned full size.

forven.probation_rules holds the arithmetic (ladder, demotion triggers, the
exchange-minimum rule); forven.probation the record, the manual actions and the
hourly watchdog. Most tests stub the stage change. Admission regression tests use the
real lifecycle transaction with isolated dependencies.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from forven import policy, probation, probation_rules as rules
from forven.db import get_db, kv_get

K = dict(rules.DEFAULTS)


# --- the rules -----------------------------------------------------------------


def test_ladder_starts_small_and_earns_full_size():
    assert [rules.ladder_size_pct(n, K) for n in (0, 4, 5, 9, 10, 30)] == [25.0, 25.0, 50.0, 50.0, 100.0, 100.0]
    assert rules.next_step(3, K) == {"at_trades": 5, "size_pct": 50.0}
    assert rules.next_step(7, K) == {"at_trades": 10, "size_pct": 100.0}
    assert rules.next_step(10, K) is None


def test_settings_bound_and_order_the_ladder():
    knobs = rules.settings({"probation": {"start_size_pct": 60, "step_size_pct": 40, "step_trades": 12, "graduate_trades": 4}})
    assert knobs["step_size_pct"] == 60  # a step never shrinks the size
    assert knobs["graduate_trades"] == 12  # full size never comes before the step
    assert rules.settings({"probation": {"start_size_pct": "junk"}})["start_size_pct"] == 25.0


def test_backtest_returns_in_percent_are_read_as_ratios():
    assert rules.normalise_backtest_returns([1.2, -0.8, 2.5]) == pytest.approx([0.012, -0.008, 0.025])
    assert rules.normalise_backtest_returns([0.012, -0.008]) == [0.012, -0.008]


def test_margin_return_is_independent_of_position_size():
    small = {"entry_price": 100.0, "size": 0.5, "leverage": 2, "pnl_usd": 1.0}
    big = {"entry_price": 100.0, "size": 5.0, "leverage": 2, "pnl_usd": 10.0}
    assert rules.margin_return(small) == pytest.approx(0.04)
    assert rules.margin_return(big) == pytest.approx(0.04)
    no_pnl = {"entry_price": 100.0, "exit_price": 98.0, "size": 1, "leverage": 3, "direction": "short"}
    assert rules.margin_return(no_pnl) == pytest.approx(0.06)


BACKTEST = [0.02, -0.01, 0.015, -0.01, 0.03, -0.012, 0.01, 0.02, -0.01, 0.025] * 3


def test_inside_the_backtest_range_hits_no_trigger():
    assert rules.demotion_reasons([0.02, -0.01, 0.01], BACKTEST, K) == []


def test_each_demotion_trigger():
    keys = lambda hits: {h["key"] for h in hits}  # noqa: E731
    crash = [-0.03] * 6
    assert {"drawdown", "losing_streak", "below_band"} <= keys(rules.demotion_reasons(crash, BACKTEST, K))
    assert keys(rules.demotion_reasons([0.01], BACKTEST, K, sequential_state="fail")) == {"sequential_fail"}
    cost = {"trades": 5, "measured_bps": 40.0, "modeled_bps": 13.0}
    assert keys(rules.demotion_reasons([0.01], BACKTEST, K, cost=cost)) == {"costs"}
    assert keys(rules.demotion_reasons([0.01], BACKTEST, K, cost={**cost, "trades": 4})) == set()
    assert keys(rules.demotion_reasons([0.01], BACKTEST, K, mismatched_trades=2)) == {"signal_mismatch"}


@pytest.mark.parametrize(
    "qty,full,price,step",
    [
        (0.025, 0.2, 100, None),
        (0.02, 0.102, 100, None),
        (0.006, 0.06, 693.89, 0.01),
        (20, 300, 0.1426, 1),
        # Historical $6.79 full-size ZEC request. Even a roomy account cap grants no increase.
        (0.00245, 0.0098, 693, 0.01),
        (4.999, 5, 2, 0.1),
        (0.019, 0.2, 693, 0.01),
    ],
)
def test_min_order_rule_never_spends_more_to_meet_a_minimum(qty, full, price, step):
    units, why = rules.min_order_units(
        units=qty,
        full_units=full,
        price=price,
        min_notional_usd=10,
        stop_price=640,
        risk_cap_usd=99999,
        size_step=step,
        buffer=100,
    )
    assert units is None
    assert why.split(":")[0] in {"zero_after_rounding", "below_minimum"}


def test_min_order_rule_accepts_exact_boundary_and_only_rounds_down():
    params = dict(price=2, min_notional_usd=10, size_step=0.1, full_units=6)
    assert rules.min_order_units(units=5, **params) == (5, None)
    assert rules.min_order_units(units=5.1999, **params) == (5.1, None)
    assert rules.min_order_units(units=7, **params) == (6, None)
    units, why = rules.min_order_units(units=5, **params, stop_price=1.5, risk_cap_usd=2.49)
    assert units is None and "per_trade_cap" in why


@pytest.mark.parametrize("key", ["units", "price", "full_units", "size_step", "min_notional_usd"])
@pytest.mark.parametrize("value", [0, -1, True, float("nan"), float("inf")])
def test_min_order_rule_rejects_invalid_data(key, value):
    params = dict(units=5, full_units=6, price=2, min_notional_usd=10, size_step=0.1)
    params[key] = value
    units, why = rules.min_order_units(**params)
    assert units is None and "invalid_size" in why


# --- the record and the actions -------------------------------------------------


NOW = datetime.now(timezone.utc)


def _strategy(sid="S1", stage="paper", days_in_stage=10, metrics=None):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, display_id, type, runtime_type, symbol, timeframe, params, stage, status, "
            "metrics, stage_changed_at, created_at) VALUES (?, ?, ?, 'rsi', 'rsi', 'BTC/USDT', '4h', '{}', ?, ?, ?, ?, ?)",
            (sid, f"{sid}-rsi", sid, stage, stage, json.dumps(metrics or {}),
             (NOW - timedelta(days=days_in_stage)).isoformat(), NOW.isoformat()),
        )


def _trade(sid, *, execution_type="paper", kernel=True, status="CLOSED", pnl_usd=1.0, opened_days_ago=1, tid=None):
    sd = {"kernel_managed": kernel, "pnl_is_equity_fraction": kernel, "validation_result_id": "validated"}
    opened = datetime.now(timezone.utc) - timedelta(days=opened_days_ago)
    with get_db() as conn:
        n = conn.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"]
        conn.execute(
            "INSERT INTO trades (id, strategy, strategy_id, asset, direction, entry_price, exit_price, size, leverage, "
            "pnl_usd, pnl_pct, status, execution_type, signal_data, opened_at, closed_at, timeframe) "
            "VALUES (?, ?, ?, 'BTC', 'long', 100, 101, 1, 1, ?, 0.01, ?, ?, ?, ?, ?, '4h')",
            (tid or f"T{n}", sid, sid, pnl_usd, status, execution_type, json.dumps(sd),
             opened.isoformat(),
             None if status == "OPEN" else min(opened + timedelta(seconds=1), datetime.now(timezone.utc)).isoformat()),
        )


@pytest.fixture
def admission_env(forven_db, monkeypatch, liquid_market):
    """Probation with the outside world stubbed: every entry check passes unless a test says otherwise."""
    from tests.gauntlet_artifact_fixtures import seed_venue_comparison

    seed_venue_comparison("BTC/USDT", "4h")
    state = {"transitions": [], "refusal": None, "executable": True, "pace": (6.0, 0.01)}

    monkeypatch.setattr(policy, "evaluate_live_evidence", lambda sid, cfg=None: {"state": "continue"})
    monkeypatch.setattr(policy, "_backtest_pace", lambda metrics: state["pace"])
    monkeypatch.setattr(policy, "_check_engine_artifact_freshness", lambda sid: (True, "fresh"))
    monkeypatch.setattr(policy, "holdout_gate_reason", lambda sid, submit=False, stage="paper": None)
    monkeypatch.setattr(policy, "strategy_container_coins", lambda sid, symbol=None: None)
    monkeypatch.setattr(
        "forven.strategies.execution_contract.execution_binding",
        lambda row, **kw: ({"result_id": "validated", "timeframe": "4h", "trade_mode": "both"}, None)
        if state["executable"] else ({}, "settings changed"),
    )
    monkeypatch.setattr("forven.exchange.risk.go_live_refusal", lambda conn, sid, candidate_weight=None: state["refusal"])
    monkeypatch.setattr(probation, "backtest_returns", lambda sid, cfg, **kw: (list(BACKTEST), {}))
    monkeypatch.setattr(
        probation,
        "robustness_verdicts",
        lambda sid, test_types=None, **kwargs: {
            t: {"status": "pass", "verdict": "PASS", "stale": False}
            for t in (test_types or [x[0] for x in rules.ROBUSTNESS_TESTS])
        },
    )
    monkeypatch.setattr(probation, "_notify", lambda *a, **k: None)
    return state


@pytest.fixture
def env(admission_env, monkeypatch):
    state = admission_env

    def fake_transition(strategy_id, target, reason="", actor="system", force=False, probation_entry=False, **kw):
        state["transitions"].append((strategy_id, target, actor, force, probation_entry))
        with get_db() as conn:
            now = datetime.now(timezone.utc).isoformat()
            conn.execute("UPDATE strategies SET stage = ?, status = ?, stage_changed_at = ? WHERE id = ?",
                         (target, target, now, strategy_id))
            if probation_entry:
                ctx = kw["probation_context"]
                probation.record_admission(conn, strategy_id, actor=actor, entered_at=now, probation=True,
                                           size=ctx["size"], bypassed=ctx["bypassed"])
        return {"from": "x", "to": target}

    monkeypatch.setattr("forven.brain.transition_stage", fake_transition)
    return state


def test_missing_authorization_blocks_entries(env):
    _strategy("S1", stage="live_graduated")
    assert probation.order_scale("S1")[0] == 0
    assert probation.blocks_new_entries("S1")


def test_paper_confirmation_counts_only_the_replays_own_trades(env):
    _strategy("S1")
    for _ in range(4):
        _trade("S1")
    _trade("S1", kernel=False)
    report = probation.entry_check("S1")
    assert report["confirmation"] == {"matched": 4, "mismatched": 1, "closed": 5}
    assert not report["eligible"]
    assert [c["key"] for c in report["failing"]] == ["paper_confirmation"]
    _trade("S1")
    assert probation.entry_check("S1")["eligible"]


def test_a_losing_paper_record_waits(env):
    _strategy("S1")
    for _ in range(5):
        _trade("S1")
    with get_db() as conn:
        conn.execute("UPDATE trades SET pnl_pct = -0.5 WHERE strategy_id = 'S1'")
    report = probation.entry_check("S1")
    assert [c["key"] for c in report["failing"]] == ["paper_breakeven"]
    with get_db() as conn:
        conn.execute("UPDATE trades SET pnl_pct = 0.6 WHERE id = (SELECT id FROM trades WHERE strategy_id = 'S1' LIMIT 1)")
        conn.execute("UPDATE trades SET pnl_pct = 0.0 WHERE strategy_id = 'S1' AND pnl_pct < 0")
    assert probation.entry_check("S1")["eligible"]


def test_slow_strategy_needs_two_trades_and_three_weeks(env):
    env["pace"] = (1.0, 0.01)
    _strategy("S1", days_in_stage=10)
    _trade("S1")
    report = probation.entry_check("S1")
    assert report["slow"] and not report["eligible"]
    with get_db() as conn:
        conn.execute("UPDATE strategies SET stage_changed_at = ? WHERE id = 'S1'", ((NOW - timedelta(days=22)).isoformat(),))
    # Still only 1 matching trade: not enough after raising slow_confirm_trades to 2.
    assert not probation.entry_check("S1")["eligible"]
    _trade("S1")  # 2nd matching trade within the window
    assert probation.entry_check("S1")["eligible"]


def test_operator_start_types_probation_and_trades_at_the_start_size(env):
    _strategy("S1")
    for _ in range(5):
        _trade("S1")
    with pytest.raises(probation.ProbationError) as exc:
        probation.start("S1", actor="api")
    assert exc.value.needs_confirm == "PROBATION"
    out = probation.start("S1", actor="api", confirm="probation")
    assert env["transitions"][-1] == ("S1", "live_graduated", "api", False, True)
    assert out["in_probation"]
    assert probation.order_scale("S1") == (0.25, {"size_pct": 25.0, "state": "active"})


def test_bypass_skips_neither_evidence_nor_account_checks(env):
    _strategy("S1")
    with pytest.raises(probation.ProbationError):
        probation.start("S1", actor="api", confirm="PROBATION")  # no paper trades yet
    with pytest.raises(probation.ProbationError, match="paper trades match"):
        probation.start("S1", actor="api", confirm="PROBATION", bypass=True)

    _strategy("S2")
    env["refusal"] = "S9 already trades BTC long live"
    with pytest.raises(probation.ProbationError) as exc:
        probation.start("S2", actor="api", confirm="PROBATION", bypass=True)
    assert "Room on the live account" in str(exc.value)


def test_watchdog_never_bypasses(env):
    _strategy("S1")
    _automation(auto_entry=True)
    with pytest.raises(probation.ProbationError):
        probation.start("S1", actor="probation", bypass=True)


def _in_probation(env, sid="S1", trades=0, pnl=1.0):
    _strategy(sid)
    for _ in range(5):
        _trade(sid)
    probation.start(sid, actor="api", confirm="PROBATION")
    for i in range(trades):
        _trade(sid, execution_type="live", pnl_usd=pnl, opened_days_ago=0)


def _automation(**flags):
    probation.set_automation(flags, actor="test", confirm="PROBATION")


def test_turning_automation_on_needs_the_typed_confirmation(env):
    assert probation.get_automation()["auto_entry"] is False
    assert probation.get_automation()["auto_demote"] is False
    with pytest.raises(probation.ProbationError):
        probation.set_automation({"auto_entry": True}, actor="api")
    probation.set_automation({"auto_demote": True}, actor="api")  # turning safety net on needs nothing
    with pytest.raises(probation.ProbationError):
        probation.set_automation({"auto_demote": False}, actor="api")
    probation.set_automation({"auto_demote": False}, actor="api", confirm="PROBATION")
    probation.set_automation({"auto_entry": True}, actor="api", confirm="PROBATION")
    assert probation.get_automation()["auto_entry"] is True
    probation.set_automation({"auto_entry": False}, actor="api")  # switching off needs nothing


def test_size_steps_only_with_automatic_probation(env):
    _in_probation(env, trades=5)
    probation.tick()
    assert probation.get_record("S1")["size_pct"] == 25.0
    _automation(auto_entry=True)
    out = probation.tick()
    assert out["stepped"] == ["S1"]
    assert probation.get_record("S1")["size_pct"] == 50.0


def test_hand_set_size_holds_until_the_ladder_is_resumed(env):
    _in_probation(env, trades=5)
    _automation(auto_entry=True)
    probation.set_size("S1", 30, actor="api")
    probation.tick()
    assert probation.get_record("S1")["size_pct"] == 30.0
    probation.set_size("S1", None, actor="api")
    assert probation.get_record("S1")["size_pct"] == 50.0


def test_graduation_needs_go_live_from_an_operator(env, monkeypatch):
    monkeypatch.setattr("forven.policy.strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "general"}})
    _in_probation(env, trades=10)
    with pytest.raises(probation.ProbationError) as exc:
        probation.graduate("S1", actor="api", confirm="PROBATION")
    assert exc.value.needs_confirm == "GO LIVE"
    probation.graduate("S1", actor="api", confirm="GO LIVE")
    assert probation.get_record("S1")["state"] == "graduated"
    assert probation.order_scale("S1") == (1.0, None)


def test_automatic_graduation_waits_for_its_switch(env, monkeypatch):
    monkeypatch.setattr("forven.policy.strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "general"}})
    _in_probation(env, trades=10)
    _automation(auto_entry=True)
    out = probation.tick()
    assert out["graduated"] == [] and probation.get_record("S1")["size_pct"] == 50.0
    _automation(auto_entry=True, auto_graduate=True)
    assert probation.tick()["graduated"] == ["S1"]


def test_triggers_demote_and_an_open_position_runs_to_its_exit_first(env):
    _automation(auto_demote=True)
    _in_probation(env, trades=6, pnl=-3.0)
    _trade("S1", execution_type="live", status="OPEN", opened_days_ago=0, tid="OPEN1")
    out = probation.tick()
    assert out["demoting"] == ["S1"]
    rec = probation.get_record("S1")
    assert rec["state"] == "demoting"
    assert probation.blocks_new_entries("S1")
    assert probation.order_scale("S1")[0] == 0  # no new exposure while managing the exit
    assert env["transitions"][-1][1] == "live_graduated"  # not moved yet

    with get_db() as conn:
        conn.execute("UPDATE trades SET status = 'CLOSED' WHERE id = 'OPEN1'")
    out = probation.tick()
    assert out["demoted"] == ["S1"]
    assert env["transitions"][-1][:4] == ("S1", "paper", "probation", True)
    rec = probation.get_record("S1")
    assert rec["state"] == "demoted" and rec["demotion_count"] == 1


def test_no_automatic_demotion_when_switched_off(env):
    _in_probation(env, trades=6, pnl=-3.0)
    _automation(auto_demote=False)
    assert probation.tick()["demoting"] == []
    assert probation.get_record("S1")["state"] == "active"


def test_a_demoted_strategy_waits_out_its_cooldown(env):
    _in_probation(env)
    probation.demote("S1", actor="api", reason="by hand")
    assert probation.get_record("S1")["state"] == "demoted"
    for _ in range(5):
        _trade("S1", opened_days_ago=0)
    report = probation.entry_check("S1")
    assert [c["key"] for c in report["failing"]] == ["cooldown"]


def test_second_demotion_archives(env):
    _in_probation(env)
    probation.demote("S1", actor="api", reason="first")
    with get_db() as conn:
        conn.execute("UPDATE strategy_probation SET last_demoted_at = ? WHERE strategy_id = 'S1'",
                     ((NOW - timedelta(days=40)).isoformat(),))
    for _ in range(5):
        _trade("S1", opened_days_ago=0)
    probation.start("S1", actor="api", confirm="PROBATION")
    probation.demote("S1", actor="api", reason="second")
    assert env["transitions"][-1][1] == "archived"
    assert probation.get_record("S1")["demotion_count"] == 2


@pytest.mark.parametrize("change", ["release", "other_stay", "new_revision", "disabled", "approval", "stale_settings"])
def test_second_demotion_waits_for_hold_and_only_archives_that_paper_stay(
    admission_env: dict, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from forven import brain

    _strategy(stage="live_graduated")
    probation._save("S1", state=rules.STATE_ACTIVE, size_pct=25.0, entered_at=NOW.isoformat(),
                    entered_by="api", demotion_count=1)
    notices = []
    monkeypatch.setattr(probation, "_notify", lambda *args, **kw: notices.append(kw["kind"]))
    _trade("S1", tid="pending", status="OPEN")
    result = probation.demote("S1", actor="api", reason="second")
    rec = result["record"]
    assert result["stage"] == "paper" and rec["demotion_count"] == 2
    assert rec["history"][-1]["event"] == "demoted"
    assert notices == ["demoting", "demoted"]
    assert "demotion_pending" in {item["key"] for item in probation.entry_check("S1")["failing"]}
    probation.check_live_records()
    assert notices == ["demoting", "demoted"]
    with get_db() as conn:
        conn.execute("UPDATE trades SET status='CLOSED' WHERE id='pending'")
        if change == "other_stay":
            conn.execute("UPDATE strategies SET stage_changed_at='2020-02-01' WHERE id='S1'")
        if change == "approval":
            conn.execute(
                """INSERT INTO approvals(approval_type, target_type, target_id, requested_status, status, actor,
                       created_at, updated_at) VALUES ('strategy_promotion_approval','strategy','S1','live_graduated',
                       'pending_approval','system',datetime('now'),datetime('now'))""",
            )
    cfg = probation.config()
    if change == "disabled":
        cfg["probation"]["archive_after_demotions"] = 0
    if change == "stale_settings":
        from forven.db import kv_set

        kv_set("forven:pipeline_thresholds", {**cfg, "probation": {**cfg["probation"], "archive_after_demotions": 3}})
    if change == "new_revision":
        probation._save("S1", history_event={"event": "ended_outside_probation"})
        stale = brain.transition_stage(
            "S1", "archived", actor="probation", reason="prior review", force=True,
            evidence={"demotion_revision": rec["updated_at"]},
        )
        assert stale["reason_code"] == "stale_validation"
    probation.check_live_records(cfg)
    probation.check_live_records(cfg)
    rec = probation.get_record("S1")
    assert rec["demotion_count"] == 2
    archived = change == "release"
    assert notices.count("archived") == int(archived)
    assert sum(e["event"] == "archived" for e in rec["history"]) == int(archived)
    with get_db() as conn:
        row = conn.execute("SELECT stage, status_reason FROM strategies WHERE id='S1'").fetchone()
        assert row["stage"] == ("archived" if archived else "paper")
        if archived:
            assert row["status_reason"] == "probation_demoted:2"


@pytest.mark.parametrize("strike", [True, False])
def test_repeated_demotion_cannot_reclassify_an_exit_in_progress(env: dict, strike: bool) -> None:
    _in_probation(env)
    _trade("S1", execution_type="live", tid="pending", status="OPEN")
    probation.demote("S1", actor="api", reason="original", strike=strike)
    probation.demote("S1", actor="api", reason="repeated", strike=not strike)
    with get_db() as conn:
        conn.execute("UPDATE trades SET status='CLOSED' WHERE id='pending'")
    probation.check_live_records()
    rec = probation.get_record("S1")
    assert rec["demotion_count"] == int(strike)
    assert bool(rec["last_demoted_at"]) is strike
    assert [h["reason"] for h in rec["history"] if h["event"] == "demotion_started"] == ["original"]


def test_pause_stops_new_entries(env):
    _in_probation(env)
    probation.pause("S1", True, actor="api")
    assert probation.blocks_new_entries("S1") == "probation entries paused"
    probation.pause("S1", False, actor="api")
    assert probation.blocks_new_entries("S1") is None


def test_ready_list_and_automatic_entry(env):
    _strategy("S1")
    for _ in range(5):
        _trade("S1")
    _strategy("S2")
    out = probation.tick()
    assert out["ready"] == ["S1"] and out["started"] == []
    ready = kv_get(probation.READY_KV_KEY)["strategies"]
    assert [r["strategy_id"] for r in ready] == ["S1", "S2"] and ready[0]["eligible"]

    _automation(auto_entry=True)
    assert probation.tick()["started"] == ["S1"]
    assert probation.get_record("S1")["entered_by"] == "probation"


def test_watchdog_starts_the_held_back_test_once_everything_else_passes(env, monkeypatch):
    """The one-shot held-back test used to run only when an operator pressed
    Start, while the strategy read "waiting for the held-back test" and never
    reached Needs you. The watchdog now spends the shot once nothing else
    stands in the way, a few per run; reading the list never spends one."""
    import forven.policy as policy

    holdouts = {"S1": "missing", "S2": "missing", "S3": "missing", "S4": "pass"}
    submitted = []

    def fake_gate(sid, submit=False, stage="paper"):
        if submit and holdouts[sid] == "missing":
            submitted.append(sid)
            holdouts[sid] = "running"
        if holdouts[sid] == "pass":
            return None
        return ("Held-back test pending", "holdout_pending")

    monkeypatch.setattr(policy, "holdout_gate_reason", fake_gate)
    monkeypatch.setattr(probation, "_holdout_missing", lambda sid: holdouts[sid] == "missing")
    monkeypatch.setattr(probation, "HOLDOUT_SUBMITS_PER_TICK", 1)
    monkeypatch.setattr("forven.paper_door.holdout_at_paper", lambda cfg: False)  # the live hop runs it
    for sid in ("S1", "S2", "S3", "S4"):
        _strategy(sid)
    for sid in ("S1", "S2", "S4"):
        for _ in range(5):
            _trade(sid)
    # S3 has no matching paper trades yet: its shot is not spent.

    probation.ready_cache()
    assert submitted == []

    out = probation.tick()
    assert submitted == ["S1"]  # one per run
    assert out["ready"] == ["S4"]
    probation.tick()
    assert submitted == ["S1", "S2"]
    probation.tick()
    assert submitted == ["S1", "S2"]  # S3 still waits on paper; S4 already passed

    report = probation.entry_check("S3")
    assert [c["key"] for c in report["failing"]] == ["paper_confirmation", "held_back"]
    assert report["holdout_submitted"] is False


def test_a_ready_list_from_older_code_is_recomputed_on_read(env, monkeypatch):
    """After an upgrade the hourly list can still hold the old code's verdicts
    (pre-#246 it sized every strategy at full size: "no room live")."""
    from forven.db import kv_set

    _strategy("S1")
    for _ in range(5):
        _trade("S1")
    kv_set(probation.READY_KV_KEY, {"checked_at": probation._iso(), "strategies": [{
        "strategy_id": "S1", "eligible": False,
        "failing": [{"key": "live_admission", "label": "Room on the live account", "detail": "full size"}],
    }]})
    started = []
    monkeypatch.setattr(probation, "start", lambda *a, **k: started.append(a))
    _automation(auto_entry=True)

    fresh = probation.ready_cache()
    assert fresh["format"] == probation.READY_FORMAT
    assert [(r["strategy_id"], r["eligible"]) for r in fresh["strategies"]] == [("S1", True)]
    assert started == []  # reading never starts probation; the watchdog does
    assert probation.ready_cache()["checked_at"] == fresh["checked_at"]  # current: served as stored

    # Other knobs, or a list older than two hours, are recomputed too.
    stale = dict(fresh, checked_at=(datetime.now(timezone.utc) - timedelta(hours=3)).isoformat())
    kv_set(probation.READY_KV_KEY, stale)
    assert probation.ready_cache()["checked_at"] != stale["checked_at"]


def test_a_recompute_on_read_does_not_swallow_the_ready_notification(env, monkeypatch):
    told = []
    monkeypatch.setattr(probation, "_notify", lambda sid, *a, **k: told.append(sid))
    _strategy("S1")
    for _ in range(5):
        _trade("S1")
    probation.ready_cache()  # the explain view reads first
    assert told == []
    probation.tick()
    probation.tick()
    assert told == ["S1"]  # told once, by the watchdog


def test_capacity_limits_probation(env, monkeypatch):
    _in_probation(env, "S1")
    probation.config  # noqa: B018
    cfg = probation.config()
    cfg["probation"]["max_strategies"] = 1
    _strategy("S2")
    for _ in range(5):
        _trade("S2")
    report = probation.entry_check("S2", cfg)
    assert [c["key"] for c in report["failing"]] == ["capacity"]


def test_full_live_drops_back_to_probation_on_a_trigger(env, monkeypatch):
    _automation(auto_demote=True)
    monkeypatch.setattr("forven.policy.strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "general"}})
    _in_probation(env, trades=10)
    probation.graduate("S1", actor="api", confirm="GO LIVE")
    for _ in range(8):
        _trade("S1", execution_type="live", pnl_usd=-3.0, opened_days_ago=0)
    probation.tick()
    rec = probation.get_record("S1")
    assert rec["state"] == "active" and rec["size_pct"] == 25.0


def test_repeated_watchdog_runs_never_authorize_an_orphan(env):
    _strategy("S2", stage="live_graduated", days_in_stage=3)
    for _ in range(2):
        probation.tick()
        assert probation.get_record("S2") is None
        assert probation.status("S2")["entry_block"]


def test_scanner_reads_probation_scale_without_importing_the_cycle():
    import ast
    from pathlib import Path

    tree = ast.parse(Path(probation.__file__).read_text(encoding="utf-8"))
    first_party = {
        node.module for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("forven")
    } | {
        alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
        for alias in node.names if alias.name.startswith("forven")
    }
    # Only the leaf: everything else is imported by name.
    assert first_party <= {"forven"}


def test_watchdog_job_is_added_alone_and_survives_reconcile():
    from forven import scheduler

    scheduler.seed_forven_jobs()
    with get_db() as conn:
        conn.execute("DELETE FROM scheduler_jobs WHERE id = 'forven-probation-watchdog'")
        conn.execute("UPDATE scheduler_jobs SET enabled = 0 WHERE id = 'forven-weekly-review'")
    # An install seeded before probation gets just the new row, not a full
    # reseed that would turn the operator's disabled job back on.
    assert scheduler.reconcile_forven_jobs() == {"removed": 0, "added": 0}
    with get_db() as conn:
        rows = {r["id"]: r["enabled"] for r in conn.execute("SELECT id, enabled FROM scheduler_jobs")}
    assert rows["forven-probation-watchdog"] == 1
    assert rows["forven-weekly-review"] == 0
    assert scheduler.reconcile_forven_jobs() == {"removed": 0, "added": 0}


def test_paper_reaches_live_only_through_probation(forven_db):
    from forven.brain import transition_stage

    _strategy("S1")
    out = transition_stage("S1", "live_graduated", reason="agent asked", actor="system")
    assert out["to"] in ("paper", "paper_trading") and out.get("reason_code") == "probation_required"
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id = 'S1'").fetchone()["stage"] == "paper"


def test_pipeline_view_shows_probation_as_its_own_stage(env):
    from forven.pipeline_explain import explain_pipeline, explain_strategy

    _strategy("S1")
    for _ in range(5):
        _trade("S1")
    paper = explain_strategy("S1")["strategy"]
    assert paper["status"] == "ready" and paper["next_transition"]["to_stage"] == "probation"
    assert paper["next_action"]["key"] == "start_probation"
    probation.start("S1", actor="api", confirm="PROBATION")
    live = explain_strategy("S1")["strategy"]
    assert (live["stage"], live["pipeline_stage"], live["status"]) == ("live_graduated", "probation", "probation")
    assert live["evidence"]["probation"]["size_pct"] == 25.0
    assert live["next_transition"]["label"] == "Probation → Live"
    assert explain_pipeline()["counts"]["by_pipeline_stage"] == {"probation": 1}


def test_pending_full_size_go_live_requests_are_closed(forven_db):
    from forven.migrations import _m_2026_10_close_paper_live_promotion_approvals as close

    with get_db() as conn:
        for target in ("live_graduated", "paper"):
            conn.execute(
                "INSERT INTO approvals (approval_type, target_type, target_id, requested_status, status, actor, "
                "created_at, updated_at) VALUES ('strategy_promotion_approval', 'strategy', 'S1', ?, "
                "'pending_approval', 'system', '2026-10-20', '2026-10-20')",
                (target,),
            )
        close(conn)
        rows = dict(conn.execute("SELECT requested_status, status FROM approvals").fetchall())
    assert rows == {"live_graduated": "expired", "paper": "pending_approval"}


def test_scarce_held_back_tests_go_to_the_best_paper_record_first(env, monkeypatch):
    import forven.policy as policy

    holdouts = {"S1": "missing", "S2": "missing"}
    submitted = []

    def fake_gate(sid, submit=False, stage="paper"):
        if submit and holdouts[sid] == "missing":
            submitted.append(sid)
            holdouts[sid] = "running"
        return ("Held-back test pending", "holdout_pending")

    monkeypatch.setattr(policy, "holdout_gate_reason", fake_gate)
    monkeypatch.setattr(probation, "_holdout_missing", lambda sid: holdouts[sid] == "missing")
    monkeypatch.setattr(probation, "HOLDOUT_SUBMITS_PER_TICK", 1)
    monkeypatch.setattr("forven.paper_door.holdout_at_paper", lambda cfg: False)
    returns = {"S1": 0.5, "S2": 4.0}
    for sid in ("S1", "S2"):  # S1 entered paper first
        _strategy(sid)
        for _ in range(5):
            _trade(sid)
        with get_db() as conn:
            conn.execute("UPDATE trades SET pnl_pct=? WHERE strategy_id=?", (returns[sid] / 100, sid))

    probation.tick()
    assert submitted == ["S2"]


def test_cost_coverage_never_rounds_up_to_the_bar():
    assert probation._floor_tenth(1.96) == 1.9
    assert probation._floor_tenth(2.0) == 2.0
    assert probation._floor_tenth(2.04) == 2.0


def _priced_trade(sid, *, asset="BTC", direction="long", entry=100.0, exit_=101.0, kernel=True):
    _trade(sid, kernel=kernel)
    with get_db() as conn:
        conn.execute(
            "UPDATE trades SET asset = ?, direction = ?, entry_price = ?, exit_price = ?, "
            "fill_entry_price = ?, fill_exit_price = ? WHERE rowid = (SELECT MAX(rowid) FROM trades)",
            (asset, direction, entry, exit_, entry, exit_),
        )


def test_real_paper_fills_on_the_home_coin_can_prove_the_edge(env):
    """A thin backtest edge passes when 10+ matching paper trades on the coin
    probation would trade average at least the same multiple of costs."""
    env["pace"] = (6.0, 0.0001)  # backtest: (0.0001 + 0.0013) / 0.0013 = 1.08x
    _strategy("S1")
    for _ in range(9):
        _priced_trade("S1", entry=100.0, exit_=100.5)  # +0.5% = 3.8x costs
    report = probation.entry_check("S1")
    edge = next(c for c in report["checks"] if c["key"] == "edge_covers_costs")
    assert edge["ok"] is False and "paper: 9 of 10 matching trades on BTC" in edge["detail"]

    _priced_trade("S1", direction="short", entry=100.0, exit_=99.5)
    edge = next(c for c in probation.entry_check("S1")["checks"] if c["key"] == "edge_covers_costs")
    assert edge["ok"] is True and "10 matching paper trades on BTC average 3.8x" in edge["detail"]


def test_paper_edge_ignores_other_coins_and_non_replay_trades(env):
    env["pace"] = (6.0, 0.0001)
    _strategy("S1")
    for _ in range(10):
        _priced_trade("S1", asset="ETH", entry=100.0, exit_=105.0)  # not the home coin
        _priced_trade("S1", kernel=False, entry=100.0, exit_=105.0)  # not the replay's own
    edge = next(c for c in probation.entry_check("S1")["checks"] if c["key"] == "edge_covers_costs")
    assert edge["ok"] is False


def test_overview_marks_what_each_probation_row_asks_of_the_operator(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import probation, probation_rules as rules

    _strategy("S1", stage="live_graduated")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategy_probation(strategy_id,state,size_pct,entered_at) VALUES ('S1',?,25,?)",
            (rules.STATE_ACTIVE, NOW.isoformat()),
        )
        conn.executemany(
            "INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at) VALUES ('S1',?,?,?)",
            [("gauntlet", "paper", (NOW - timedelta(days=10)).isoformat()),
             ("paper", "live_graduated", NOW.isoformat())],
        )
    k = rules.settings(probation.config())
    monkeypatch.setattr(probation, "get_automation", lambda: {"auto_entry": False, "auto_graduate": False, "auto_demote": True})
    rec = probation.get_record("S1")
    assert rec is not None

    trigger = {"key": "drawdown", "label": "Drawdown past the backtest's worst", "detail": ""}
    failed = probation._verdict(rec, {"live_trades": 3, "triggers": [trigger]}, {}, k)
    assert failed["verdict"] == "failed" and "Drawdown" in failed["verdict_detail"]

    monkeypatch.setattr(probation, "graduation_check", lambda *a, **kw: {"eligible": True, "checks": [], "failing": []})
    ready = probation._verdict(rec, {"live_trades": int(k["graduate_trades"]), "triggers": []}, {}, k)
    assert ready["verdict"] == "ready"

    losing = {"key": "live_result", "label": "Live result", "ok": False, "detail": "-3%"}
    monkeypatch.setattr(probation, "graduation_check", lambda *a, **kw: {"eligible": False, "checks": [losing], "failing": [losing]})
    done_at_a_loss = probation._verdict(rec, {"live_trades": int(k["graduate_trades"]), "live_return_pct": -3.0, "triggers": []}, {}, k)
    assert done_at_a_loss["verdict"] == "failed" and "-3%" in done_at_a_loss["verdict_detail"]

    monkeypatch.setattr(probation, "_allocation_block", lambda *a: None)
    monkeypatch.setattr("forven.shared_pool.pool_active", lambda *a: False)
    monkeypatch.setattr(probation, "ready_cache", lambda: {})
    record = {"live_trades": int(k["step_trades"]), "triggers": [], "live_return_pct": 0.5, "live_net_usd": 1}
    monkeypatch.setattr(probation, "live_record", lambda *a: record)
    # A profitable ETH close cannot establish the BTC home-market result.
    _trade("S1", tid="away")
    with get_db() as conn:
        conn.execute("UPDATE trades SET asset='ETH' WHERE id='away'")
    held, = probation.overview()["strategies"]
    assert held["verdict"] is None
    assert held["verdict_detail"].startswith("missing_home_evidence · BTC")
    _trade("S1", tid="home")
    step, = probation.overview()["strategies"]
    assert step["verdict"] == "step" and "Earned" in step["verdict_detail"]

    assert probation._verdict(rec, {"live_trades": 0, "triggers": []}, {}, k)["verdict"] is None


def _backtest_row(sid, rid, *, hours_ago, params=None, deleted=False):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO backtest_results (result_id, strategy_id, result_type, config_json, created_at, deleted_at) "
            "VALUES (?, ?, 'backtest', ?, ?, ?)",
            (rid, sid, json.dumps({"params": params} if params is not None else {}),
             (NOW - timedelta(hours=hours_ago)).isoformat(), NOW.isoformat() if deleted else None),
        )


def test_probation_limits_skip_a_backtest_whose_trades_are_gone(forven_db, monkeypatch):
    import forven.gauntlet.deflated_sharpe as ds

    _strategy("S1", stage="live_graduated")
    _backtest_row("S1", "newest-empty", hours_ago=1)
    _backtest_row("S1", "short", hours_ago=2)
    _backtest_row("S1", "full", hours_ago=3)
    _backtest_row("S1", "trashed", hours_ago=0.5, deleted=True)
    on_disk = {"short": [0.01] * 12, "full": [0.01, -0.02] * 30, "trashed": [0.5] * 99}
    monkeypatch.setattr(ds, "trade_returns_for_row", lambda row, cfg=None: (
        list(on_disk.get(row["result_id"], [])), {"result_id": row["result_id"]}))
    probation._reference_cache.clear()

    returns, info = probation.backtest_returns("S1", {})
    assert info["result_id"] == "full" and len(returns) == 60  # most trades, not the newest
    assert info["skipped_missing"] == 1 and not info.get("unmeasured")


def test_the_pinned_backtest_is_the_reference_when_it_is_readable(forven_db, monkeypatch):
    import forven.gauntlet.deflated_sharpe as ds

    _strategy("S1", stage="live_graduated")
    _backtest_row("S1", "pinned", hours_ago=10)
    _backtest_row("S1", "bigger", hours_ago=1)
    with get_db() as conn:
        conn.execute("UPDATE strategies SET pinned_backtest_id = 'pinned' WHERE id = 'S1'")
    on_disk = {"pinned": [0.01] * 20, "bigger": [0.01] * 80}
    monkeypatch.setattr(ds, "trade_returns_for_row", lambda row, cfg=None: (
        list(on_disk.get(row["result_id"], [])), {"result_id": row["result_id"]}))
    probation._reference_cache.clear()

    returns, info = probation.backtest_returns("S1", {})
    assert info["result_id"] == "pinned" and info["pinned"] is True and len(returns) == 20


def test_a_run_with_other_params_never_sets_the_limits(forven_db, monkeypatch):
    import forven.gauntlet.deflated_sharpe as ds

    _strategy("S1", stage="live_graduated")
    with get_db() as conn:
        conn.execute("UPDATE strategies SET params = ? WHERE id = 'S1'", (json.dumps({"rsi": 14}),))
    _backtest_row("S1", "sweep", hours_ago=1, params={"rsi": 7})
    _backtest_row("S1", "mine", hours_ago=2, params={"rsi": 14})
    on_disk = {"sweep": [0.01] * 90, "mine": [0.01] * 30}
    monkeypatch.setattr(ds, "trade_returns_for_row", lambda row, cfg=None: (
        list(on_disk.get(row["result_id"], [])), {"result_id": row["result_id"]}))
    probation._reference_cache.clear()

    assert probation.backtest_returns("S1", {})[1]["result_id"] == "mine"


def test_no_backtest_trades_anywhere_is_shown_not_silent(forven_db, monkeypatch):
    import forven.gauntlet.deflated_sharpe as ds

    _strategy("S1", stage="live_graduated")
    _backtest_row("S1", "gone", hours_ago=1)
    monkeypatch.setattr(ds, "trade_returns_for_row", lambda row, cfg=None: ([], {"reason": "no_trades_in_artifact"}))
    probation._reference_cache.clear()

    returns, info = probation.backtest_returns("S1", {})
    assert returns == [] and info["unmeasured"] is True and info["reason"] == "no_backtest_trades"
    rec = {"strategy_id": "S1", "state": rules.STATE_ACTIVE, "size_pct": 25.0, "size_locked": False}
    verdict = probation._verdict(rec, {"live_trades": 2, "triggers": [], "limits_unmeasured": True}, {}, K)
    assert verdict["verdict"] == "unmeasured" and "Restore the approved backtest" in verdict["verdict_detail"]


def test_probation_max_strategies_defaults_unlimited_and_saves_via_settings(forven_db):
    from forven.api_core import PipelineSettingsUpdateBody, get_settings, put_pipeline_settings

    # Default is unlimited (0).
    assert rules.DEFAULTS["max_strategies"] == 0
    assert rules.settings(probation.config())["max_strategies"] == 0

    # Saving a cap through PUT /api/settings/pipeline reaches probation.config().
    put_pipeline_settings(
        PipelineSettingsUpdateBody(updates={"probation": {"max_strategies": 15}}, actor="test")
    )
    assert rules.settings(probation.config())["max_strategies"] == 15
    assert get_settings()["probation"]["max_strategies"] == 15

    # Setting 0 restores unlimited and persists to pipeline_thresholds.
    put_pipeline_settings(
        PipelineSettingsUpdateBody(updates={"probation": {"max_strategies": 0}}, actor="test")
    )
    assert rules.settings(probation.config())["max_strategies"] == 0
    assert get_settings()["probation"]["max_strategies"] == 0


def test_probation_cap_migration_rescues_stray_edits_and_lifts_old_default(forven_db):
    from forven.db import kv_set
    from forven.readiness_checks import apply_probation_cap_migration

    # Simulate an install with the old persisted default (10) in pipeline_thresholds
    # and a Settings edit that landed in forven:pipeline:settings before routing was fixed.
    kv_set("forven:pipeline_thresholds", {"probation": {"max_strategies": 10, "confirm_trades": 3}})
    kv_set("forven:pipeline:settings", {"probation": {"max_strategies": 0}, "promotion_mode": "manual"})

    summary = apply_probation_cap_migration(kv_get, kv_set)
    assert summary["first_run"] is True
    assert summary["rescued"] == {"max_strategies": 0}
    assert kv_get("forven:pipeline_thresholds")["probation"]["max_strategies"] == 0
    assert kv_get("forven:pipeline_thresholds")["probation"]["confirm_trades"] == 3
    assert "probation" not in kv_get("forven:pipeline:settings")

    # Idempotent: a later cap chosen by the operator stays intact.
    kv_set("forven:pipeline_thresholds", {"probation": {"max_strategies": 10}})
    assert apply_probation_cap_migration(kv_get, kv_set)["first_run"] is False
    assert kv_get("forven:pipeline_thresholds")["probation"]["max_strategies"] == 10


def test_probation_cap_migration_lifts_persisted_default_ten_to_unlimited(forven_db):
    from forven.db import kv_set
    from forven.readiness_checks import apply_probation_cap_migration

    kv_set("forven:pipeline_thresholds", {"probation": {"max_strategies": 10}})
    summary = apply_probation_cap_migration(kv_get, kv_set)
    assert summary["max_strategies"] == [10, 0]
    assert kv_get("forven:pipeline_thresholds")["probation"]["max_strategies"] == 0


def test_missing_backtest_trades_blocks_probation_entry_and_ready_list(env, monkeypatch):
    import forven.policy as policy

    _strategy("S1")
    for _ in range(5):
        _trade("S1")
    holdout_calls = []
    monkeypatch.setattr("forven.paper_door.holdout_at_paper", lambda cfg=None: False)
    monkeypatch.setattr(probation, "_holdout_missing", lambda sid: True)
    monkeypatch.setattr(policy, "holdout_gate_reason", lambda sid, submit=False, stage="paper": (holdout_calls.append(submit), None)[1])
    monkeypatch.setattr(probation, "backtest_returns", lambda sid, cfg, **kw: ([], {"reason": "no_backtest_trades", "unmeasured": True}))

    report = probation.entry_check("S1", submit_holdout_when_clear=True)
    assert not report["eligible"]
    assert [c["key"] for c in report["failing"]] == ["backtest_trades"]
    assert report["failing"][0]["bypassable"] is False
    # Never burn a one-shot holdout test before backtest trades exist on disk.
    assert holdout_calls == [False]

    # Even operator bypass cannot start real-money probation without limits.
    with pytest.raises(probation.ProbationError) as exc:
        probation.start("S1", actor="api", confirm="PROBATION", bypass=True)
    assert "Backtest trades for limits" in str(exc.value)

    # Fewer than MIN_BACKTEST_TRADES also blocks.
    monkeypatch.setattr(probation, "backtest_returns", lambda sid, cfg, **kw: ([0.01] * (rules.MIN_BACKTEST_TRADES - 1), {}))
    thin = probation.entry_check("S1")
    assert not thin["eligible"]
    assert [c["key"] for c in thin["failing"]] == ["backtest_trades"]


def test_missing_backtest_trades_blocks_graduation_even_with_bypass(env, monkeypatch):
    monkeypatch.setattr("forven.policy.strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "general"}})
    _in_probation(env, "S1", trades=10, pnl=2.0)
    monkeypatch.setattr(probation, "backtest_returns", lambda sid, cfg, **kw: ([], {"reason": "no_backtest_trades", "unmeasured": True}))

    rec = probation.get_record("S1")
    report = probation.graduation_check("S1", rec)
    assert not report["eligible"]
    assert [c["key"] for c in report["failing"]] == ["no_triggers"]
    assert report["failing"][0]["bypassable"] is False

    with pytest.raises(probation.ProbationError) as exc:
        probation.graduate("S1", actor="api", confirm="GO LIVE", bypass=True)
    assert "Inside the backtest's range" in str(exc.value)


def test_reference_miss_cache_expires_quickly_after_backtest_is_restored(forven_db, monkeypatch):
    import forven.gauntlet.deflated_sharpe as ds

    _strategy("S1", stage="live_graduated")
    _backtest_row("S1", "bt1", hours_ago=1)
    on_disk: dict[str, list[float]] = {}
    monkeypatch.setattr(ds, "trade_returns_for_row", lambda row, cfg=None: (
        list(on_disk.get(row["result_id"], [])), {"result_id": row["result_id"]}))
    probation.invalidate_reference_cache()

    clock = [1000.0]
    monkeypatch.setattr(probation.time, "time", lambda: clock[0])

    rets, info = probation.backtest_returns("S1", {})
    assert rets == [] and info["unmeasured"] is True

    # Restore the trades file on disk; after the short miss TTL it is picked up without a restart.
    on_disk["bt1"] = [0.01, -0.005] * 5
    clock[0] += probation.REFERENCE_MISS_CACHE_SECONDS + 1.0
    rets2, info2 = probation.backtest_returns("S1", {})
    assert len(rets2) == 10 and not info2.get("unmeasured")


# --- automatic backtest rebuilds (Needs you only holds real decisions) ----------


def _missing_trades_setup(monkeypatch):
    import forven.policy as policy

    monkeypatch.setattr("forven.paper_door.holdout_at_paper", lambda cfg=None: False)
    monkeypatch.setattr(probation, "_holdout_missing", lambda sid: False)
    monkeypatch.setattr(policy, "holdout_gate_reason", lambda sid, submit=False, stage="paper": None)
    monkeypatch.setattr(probation, "backtest_returns", lambda sid, cfg, **kw: ([], {"reason": "no_backtest_trades", "unmeasured": True}))


def test_missing_backtest_trades_are_rebuilt_automatically_then_give_up(env, monkeypatch):
    _strategy("S1")
    _missing_trades_setup(monkeypatch)
    submitted: list[str] = []
    monkeypatch.setattr(probation, "_submit_backtest_rebuild", lambda sid: (submitted.append(sid), f"R{len(submitted)}")[1])

    check = next(c for c in probation.entry_check("S1")["failing"] if c["key"] == "backtest_trades")
    assert check["trades_missing"] is True and check["code"] == "backtest_rebuilding"

    reports = {"S1": probation.entry_check("S1")}
    assert probation.rebuild_missing_backtests(reports) == ["S1"]
    # Not again within the retry gap.
    assert probation.rebuild_missing_backtests(reports) == []
    assert probation.backtest_rebuild_state("S1")["state"] == "rebuilding"

    later = probation._now() + timedelta(hours=probation.BACKTEST_REBUILD_RETRY_HOURS + 1)
    monkeypatch.setattr(probation, "_now", lambda: later)
    assert probation.rebuild_missing_backtests(reports) == ["S1"]
    assert submitted == ["S1", "S1"]

    # Both tries ran and the trades are still gone: it stops and says so.
    much_later = later + timedelta(hours=probation.BACKTEST_REBUILD_RETRY_HOURS + 1)
    monkeypatch.setattr(probation, "_now", lambda: much_later)
    assert probation.rebuild_missing_backtests(reports) == []
    check = next(c for c in probation.entry_check("S1")["failing"] if c["key"] == "backtest_trades")
    assert check["code"] == "backtest_rebuild_failed"
    assert "re-run its backtest on the strategy page" in check["detail"]


def test_rebuild_record_clears_once_trades_are_back(env, monkeypatch):
    _strategy("S1")
    _missing_trades_setup(monkeypatch)
    monkeypatch.setattr(probation, "_submit_backtest_rebuild", lambda sid: "R1")
    probation.rebuild_missing_backtests({"S1": probation.entry_check("S1")})
    assert "S1" in kv_get(probation.BACKTEST_REBUILD_KV_KEY)

    monkeypatch.setattr(probation, "backtest_returns", lambda sid, cfg, **kw: ([0.01] * 10, {}))
    probation.rebuild_missing_backtests({"S1": probation.entry_check("S1")})
    assert "S1" not in kv_get(probation.BACKTEST_REBUILD_KV_KEY)


def test_rebuild_stops_when_the_backtest_queue_is_full_and_skips_too_few_trades(env, monkeypatch):
    _strategy("S1")
    _strategy("S2")
    _missing_trades_setup(monkeypatch)
    monkeypatch.setattr(probation, "_submit_backtest_rebuild", lambda sid: None)  # queue full
    reports = {sid: probation.entry_check(sid) for sid in ("S1", "S2")}
    assert probation.rebuild_missing_backtests(reports) == []
    assert not kv_get(probation.BACKTEST_REBUILD_KV_KEY)  # nothing counted as a try

    # A backtest that ran but made too few trades would only do it again.
    monkeypatch.setattr(probation, "backtest_returns", lambda sid, cfg, **kw: ([0.01], {}))
    monkeypatch.setattr(probation, "_submit_backtest_rebuild", lambda sid: pytest.fail("should not rebuild"))
    check = next(c for c in probation.entry_check("S1")["failing"] if c["key"] == "backtest_trades")
    assert check["code"] == "backtest_too_few_trades"
    assert probation.rebuild_missing_backtests({"S1": probation.entry_check("S1")}) == []


def test_held_back_check_carries_its_code(env, monkeypatch):
    import forven.policy as policy

    _strategy("S1")
    monkeypatch.setattr("forven.paper_door.holdout_at_paper", lambda cfg=None: False)
    monkeypatch.setattr(
        policy, "holdout_gate_reason",
        lambda sid, submit=False, stage="paper": ("Held-back test budget for the 'trend' family is spent", "holdout_budget_exhausted"),
    )
    check = next(c for c in probation.entry_check("S1")["failing"] if c["key"] == "held_back")
    assert check["ok"] is False and check["code"] == "holdout_budget_exhausted"


def _edge_backtest_row(sid, result_id, *, params, oos_trades, avg_trade, created_days_ago=1):
    metrics = {
        "scored_window": "split",
        "in_sample": {"total_trades": oos_trades * 2, "avg_trade_pct": avg_trade,
                      "start_date": "2024-07-01T00:00:00+00:00", "end_date": "2025-11-23T00:00:00+00:00"},
        "out_of_sample": {"total_trades": oos_trades, "avg_trade_pct": avg_trade,
                          "start_date": "2025-11-24T00:00:00+00:00", "end_date": "2026-06-30T00:00:00+00:00"},
        "total_trades": oos_trades, "avg_trade_pct": avg_trade,
    }
    with get_db() as conn:
        conn.execute(
            "INSERT INTO backtest_results (result_id, strategy_id, result_type, config_json, metrics_json, created_at) "
            "VALUES (?, ?, 'backtest', ?, ?, ?)",
            (result_id, sid, json.dumps({"params": params}), json.dumps(metrics),
             (NOW - timedelta(days=created_days_ago)).isoformat()),
        )


def test_ready_entries_reuse_connections_without_caching_values(env, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import db

    _strategy("S1")
    _strategy("S2")
    key = "test:probation:probe"
    db.kv_set(key, 0)
    original = probation.entry_check
    observations = []

    def check(sid: str, cfg: dict) -> dict:
        with db.kv_read_scope() as first:
            before = db.kv_get(key)
            db.kv_set(key, before + 1)
        with db.kv_read_scope() as second:
            observations.append((first is second, before, db.kv_get(key)))
        return original(sid, cfg)

    monkeypatch.setattr(probation, "entry_check", check)
    entries = probation._ready_entries(probation.config())
    assert len(entries) == 2
    assert observations == [(True, 0, 1), (True, 1, 2)]


def test_trade_projection_preserves_sanitization_freshness_and_chart_api(
    forven_db, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import api_core
    from forven.gauntlet import deflated_sharpe

    chart = [{"timestamp": "2026-01-01", "equity": 101.0}]
    trades = [{"entry_price": 100, "exit_price": 101, "net_pnl_pct": 0.01, "fee": float("nan")}]
    detail = {"equity_curve": chart, "trades": trades}
    monkeypatch.setattr(api_core, "_build_sqlite_backtest_detail", lambda rid: detail)
    full = api_core.get_backtest_result("sample", remote_skip=True)
    assert full["equity_curve"] == chart
    assert full["trades"][0]["fee"] is None

    sanitize = api_core.json_safe_payload
    chart_visits = []

    def record(value: object) -> object:
        if value is chart:
            chart_visits.append(True)
        return sanitize(value)

    monkeypatch.setattr(api_core, "json_safe_payload", record)
    assert api_core.get_backtest_result("sample", remote_skip=True, trades_only=True) == {"trades": full["trades"]}
    row = {"result_id": "sample", "config_json": "{}", "metrics_json": "{}"}
    cfg = {"robustness_thresholds": {"deflated_sharpe_trade_scope": "oos"}}
    assert deflated_sharpe.trade_returns_for_row(row, cfg)[0] == [0.01]
    trades[0]["net_pnl_pct"] = -0.04
    assert deflated_sharpe.trade_returns_for_row(row, cfg)[0] == [-0.04]
    detail.pop("trades")
    assert deflated_sharpe.trade_returns_for_row(row, cfg)[0] == []
    assert chart_visits == []
    assert detail["equity_curve"] is chart


def test_edge_is_judged_on_the_current_params_backtest_not_stale_metrics(env, monkeypatch):
    """S21284: the stored metrics came from the quick screen (old params, no
    stops) and read 1.8x costs; the run with its current params is far above."""
    from forven import probation

    probation.invalidate_reference_cache()
    env["pace"] = (2.75, 0.00116)  # the stale screen: (0.116% + 0.13%) / 0.13% = 1.8x
    monkeypatch.setattr("forven.policy._backtest_pace", lambda metrics: (
        (3.8, 0.00309) if metrics.get("total_trades") == 30 else env["pace"]))
    _strategy("S1")
    with get_db() as conn:
        conn.execute("UPDATE strategies SET params = ? WHERE id = 'S1'", (json.dumps({"entry_window": 24, "exit_window": 8}),))
    _edge_backtest_row("S1", "old-20-10", params={"entry_window": 20, "exit_window": 10}, oos_trades=50, avg_trade=0.00116)
    _edge_backtest_row("S1", "validated", params={"entry_window": 24, "exit_window": 8}, oos_trades=30, avg_trade=0.00309)
    # 20% sized trades: equity return 0.31% but the price moves 1.55% a trade.
    trades = [{"entry_price": 100.0, "exit_price": 98.45, "direction": "short"}] * 30
    seen = []

    def fake_detail(result_id: str, remote_skip: bool = False, *, trades_only: bool = False) -> dict:
        seen.append((result_id, remote_skip, trades_only))
        return {"trades": trades}

    monkeypatch.setattr("forven.api_core.get_backtest_result", fake_detail)
    edge = next(c for c in probation.entry_check("S1")["checks"] if c["key"] == "edge_covers_costs")
    assert seen == [("validated", True, True)]  # the old-params run is never the reference
    assert edge["ok"] is True and "11.9x" in edge["detail"]


def test_edge_falls_back_to_metrics_when_trades_are_missing(env, monkeypatch):
    from forven import probation

    probation.invalidate_reference_cache()
    _strategy("S1")
    _edge_backtest_row("S1", "validated", params={}, oos_trades=30, avg_trade=0.0003)
    monkeypatch.setattr("forven.policy._backtest_pace", lambda metrics: (3.0, 0.0003))
    monkeypatch.setattr("forven.api_core.get_backtest_result", lambda rid, **kwargs: {"trades": []})
    edge = next(c for c in probation.entry_check("S1")["checks"] if c["key"] == "edge_covers_costs")
    assert edge["ok"] is False and "1.2x" in edge["detail"]  # (0.03% + 0.13%) / 0.13% = 1.23x


# --- robustness tests before probation ----------------------------------------


def _robustness_row(
    sid: str, result_type: str, *, verdict: str = "PASS", params_hash: str | None = None,
    engine_version: int | None = None, hours_ago: int = 1,
) -> None:
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION
    from tests.gauntlet_artifact_fixtures import passing_payloads

    cfg_blob: dict = {"engine_version": BACKTEST_ENGINE_VERSION if engine_version is None else engine_version}
    if result_type == "walk_forward":
        cfg_blob["request"] = {"start_date": "2024-01-01", "end_date": "2024-07-01"}
    else:
        cfg_blob["baseline_result_id"] = "validated"
    metrics = {**passing_payloads()[result_type], "verdict": verdict}
    if result_type == "walk_forward":
        metrics["baseline_hurdle"] = {"n_days": 150, "alpha_pct": 1.0}
    if result_type == "regime_split":
        metrics["profitable_regime_share"] = 0.25 if verdict == "FAIL" else 0.75
        metrics.pop("profitable_regime_pct")
    if verdict == "NOT_APPLICABLE":
        metrics = {"verdict": verdict, "not_applicable": True}
    if params_hash is not None:
        cfg_blob["params_hash"] = params_hash
    with get_db() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO backtest_results
               (result_id, strategy_id, result_type, symbol, timeframe, metrics_json, config_json,
                start_date, end_date, created_at)
               VALUES ('validated', ?, 'backtest', 'BTC/USDT','4h','{"total_trades":60}','{}',
                       '2024-01-01','2024-07-01',?)""", (sid, (NOW - timedelta(days=30)).isoformat()),
        )
        n = conn.execute("SELECT COUNT(*) AS n FROM backtest_results").fetchone()["n"]
        conn.execute(
            "INSERT INTO backtest_results (result_id, strategy_id, result_type, symbol, timeframe, config_json, metrics_json, created_at) "
            "VALUES (?, ?, ?, 'BTC/USDT', '4h', ?, ?, ?)",
            (
                f"rob-{n}-{result_type}",
                sid,
                result_type,
                json.dumps(cfg_blob),
                json.dumps(metrics),
                (NOW - timedelta(hours=hours_ago)).isoformat(),
            ),
        )


def test_probation_requires_core_robustness_tests_and_saves_holdout_shots(forven_db, monkeypatch, liquid_market):
    import forven.policy as policy
    from tests.gauntlet_artifact_fixtures import seed_venue_comparison

    seed_venue_comparison("BTC/USDT", "4h")
    holdout_submits = []
    monkeypatch.setattr(policy, "_backtest_pace", lambda metrics: (6.0, 0.01))
    monkeypatch.setattr(policy, "_check_engine_artifact_freshness", lambda sid: (True, "fresh"))
    monkeypatch.setattr(policy, "strategy_container_coins", lambda sid, symbol=None: None)
    monkeypatch.setattr("forven.strategies.execution_contract.execution_binding",
                        lambda row, **kw: ({"result_id": "validated", "timeframe": "4h", "trade_mode": "both"}, None))
    monkeypatch.setattr("forven.exchange.risk.go_live_refusal", lambda conn, sid, candidate_weight=None: None)
    monkeypatch.setattr("forven.paper_door.holdout_at_paper", lambda cfg=None: False)
    monkeypatch.setattr(probation, "_holdout_missing", lambda sid: True)
    monkeypatch.setattr(
        policy, "holdout_gate_reason",
        lambda sid, submit=False, stage="paper": (holdout_submits.append(submit), None)[1],
    )
    monkeypatch.setattr(probation, "backtest_returns", lambda sid, cfg, **kw: (list(BACKTEST), {}))

    _strategy("S1")
    for _ in range(5):
        _trade("S1")

    # Missing all required tests -> blocked with robustness_missing, no holdout shot spent.
    report = probation.entry_check("S1", submit_holdout_when_clear=True)
    assert not report["eligible"]
    check = next(c for c in report["failing"] if c["key"] == "robustness")
    assert check["code"] == "robustness_missing"
    assert "Cost stress" in check["detail"] and "Parameter jitter" in check["detail"] and "Monte Carlo" in check["detail"]
    assert holdout_submits == [False]

    # A measured failure on each required test stays visible.
    _robustness_row("S1", "cost_stress", verdict="FAIL", hours_ago=3)
    _robustness_row("S1", "param_jitter", verdict="NOT_APPLICABLE", hours_ago=3)
    _robustness_row("S1", "monte_carlo", verdict="PASS", hours_ago=3)
    _robustness_row("S1", "walk_forward", verdict="FAIL", hours_ago=3)
    _robustness_row("S1", "regime_split", verdict="FAIL", hours_ago=3)

    report = probation.entry_check("S1", submit_holdout_when_clear=True)
    assert not report["eligible"]
    check = next(c for c in report["failing"] if c["key"] == "robustness")
    assert check["code"] == "robustness_failed" and check["bypassable"] is False
    assert "failed Cost stress" in check["detail"]
    assert holdout_submits == [False, False]
    with pytest.raises(probation.ProbationError, match="failed Cost stress"):
        probation.start("S1", actor="api", confirm="PROBATION", bypass=True)
    assert probation.get_record("S1") is None
    assert holdout_submits == [False, False, False]

    # A saved false or an old client cannot waive a failed walk-forward.
    _robustness_row("S1", "cost_stress", verdict="PASS", hours_ago=1)
    cfg = probation.config()
    cfg["probation"]["require_walk_forward"] = False
    report = probation.entry_check("S1", cfg, submit_holdout_when_clear=True)
    assert report["eligible"] is False and report["version"] is None
    assert report["failing"][0]["failed_tests"] == ["Walk-forward"]
    assert holdout_submits == [False] * 4

    # All four pass, including a legitimate jitter exemption. A specialist
    # may qualify with a failed market-regime grade unless the operator opts in.
    _robustness_row("S1", "walk_forward", verdict="PASS", hours_ago=1)
    report = probation.entry_check("S1", submit_holdout_when_clear=True)
    assert report["eligible"] is True
    cleared = next(c for c in report["checks"] if c["key"] == "robustness")
    assert cleared["passed_tests"] == ["cost_stress", "param_jitter", "monte_carlo", "walk_forward"]
    assert holdout_submits == [False] * 4 + [True]

    cfg["probation"]["require_regime_split"] = True
    strict_report = probation.entry_check("S1", cfg)
    assert not strict_report["eligible"]
    check = next(c for c in strict_report["failing"] if c["key"] == "robustness")
    assert check["code"] == "robustness_failed" and check["failed_tests"] == ["Regime split"]


def test_robustness_verdicts_ignore_mismatched_params_and_stale_engine(forven_db):
    from forven.util import params_fingerprint

    _strategy("S1")
    with get_db() as conn:
        conn.execute("UPDATE strategies SET params = ? WHERE id = 'S1'", (json.dumps({"rsi": 14}),))
    cur_hash = params_fingerprint(json.dumps({"rsi": 14}))
    old_hash = params_fingerprint(json.dumps({"rsi": 7}))

    # Wrong params_hash is skipped; stale engine blocks older rows too.
    _robustness_row("S1", "cost_stress", verdict="PASS", params_hash=old_hash, hours_ago=1)
    _robustness_row("S1", "param_jitter", verdict="PASS", params_hash=cur_hash, engine_version=1, hours_ago=1)
    _robustness_row("S1", "monte_carlo", verdict="PASS", params_hash=cur_hash, hours_ago=1)

    verdicts = probation.robustness_verdicts(
        "S1", ["cost_stress", "param_jitter", "monte_carlo"], contract={"result_id": "validated"},
    )
    assert verdicts["cost_stress"]["status"] == "missing"
    assert verdicts["param_jitter"]["status"] == "missing" and verdicts["param_jitter"]["stale"] is True
    assert verdicts["monte_carlo"]["status"] == "pass"


def test_probation_write_failure_rolls_back_and_retry_starts_once(env):
    import sqlite3

    _strategy()
    for _ in range(5):
        _trade("S1")
    with get_db() as conn:
        conn.execute("CREATE TRIGGER fail_start AFTER INSERT ON strategy_probation "
                     "BEGIN SELECT RAISE(ABORT,'injected failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        probation.start("S1", actor="api", confirm="PROBATION")
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id='S1'").fetchone()[0] == "paper"
        conn.execute("DROP TRIGGER fail_start")
    assert probation.get_record("S1") is None
    probation.start("S1", actor="api", confirm="PROBATION")
    assert probation.order_scale("S1")[0] == 0.25
    assert len(probation.get_record("S1")["history"]) == 1


@pytest.mark.parametrize("missing", [1, 10])
def test_unresolved_live_trades_block_every_increase(env, monkeypatch, missing):
    monkeypatch.setattr("forven.policy.strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "general"}})
    _in_probation(env, trades=10)
    with get_db() as conn:
        conn.execute("UPDATE trades SET pnl_usd=NULL WHERE id IN "
                     "(SELECT id FROM trades WHERE execution_type='live' LIMIT ?)", (missing,))
    _automation(auto_entry=True, auto_graduate=True)
    probation.tick()
    report = probation.status("S1")
    assert report["record"]["size_pct"] == 25
    assert report["live"]["live_trades"] == 10 - missing
    assert report["live"]["closed_trades"] == 10
    assert report["live"]["unresolved_trades"] == missing
    assert report["live"]["live_return_pct"] is None
    assert not report["graduation"]["eligible"]
    with pytest.raises(probation.ProbationError):
        probation.set_size("S1", 50, actor="api")
    with pytest.raises(probation.ProbationError):
        probation.graduate("S1", actor="api", confirm="GO LIVE", bypass=True)
    with get_db() as conn:
        conn.execute("UPDATE trades SET pnl_usd=1 WHERE execution_type='live'")
    assert probation.status("S1")["graduation"]["eligible"]


def test_tiny_loss_is_not_breakeven(env):
    _in_probation(env, trades=10, pnl=-0.000001)
    report = probation.status("S1")
    assert report["live"]["live_return_pct"] < 0
    assert "live_result" in {c["key"] for c in report["graduation"]["failing"]}


def test_home_coin_sample_is_bound_to_market_and_validation(env, monkeypatch):
    monkeypatch.setattr("forven.policy.strategy_container_coins", lambda *a: ["BTC", "ETH"])
    _strategy()
    for _ in range(5):
        _priced_trade("S1", asset="ETH")
    report = probation.entry_check("S1")
    assert not report["eligible"] and report["confirmation"]["matched"] == 0
    assert report["paper_return_pct"] is None
    for _ in range(4):
        _trade("S1")
    assert not probation.entry_check("S1")["eligible"]
    _trade("S1")
    assert probation.entry_check("S1")["eligible"]
    with get_db() as conn:
        conn.execute("UPDATE trades SET pnl_pct=-0.001 WHERE asset='BTC'")
    assert not probation.entry_check("S1")["eligible"]
    with get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.validation_result_id','old') WHERE asset='BTC'")
    assert probation.entry_check("S1")["confirmation"]["matched"] == 0


def test_paused_read_failure_blocks_entries(env, monkeypatch):
    _in_probation(env)
    probation.pause("S1", True, actor="api")
    monkeypatch.setattr(probation, "_db", lambda: None)
    reason, scale, _ = probation.entry_permission("S1")
    assert reason and scale == 0


@pytest.mark.parametrize("fault", ["duplicate", "partial", "nonfinite"])
def test_bad_live_evidence_holds_size(env, fault):
    _in_probation(env, trades=10)
    with get_db() as conn:
        if fault == "duplicate":
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.kernel_entry_time', 'same') "
                         "WHERE execution_type='live'")
        elif fault == "partial":
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.close_incomplete', 1) "
                         "WHERE execution_type='live'")
        else:
            conn.execute("UPDATE trades SET pnl_usd=? WHERE execution_type='live'", (float("inf"),))
    report = probation.status("S1")
    assert report["live"]["unresolved_trades"] > 0
    assert report["live"]["live_return_pct"] is None
    assert not report["graduation"]["eligible"]


def test_custom_confirmation_and_period_reset(env, monkeypatch):
    _strategy()
    custom = {"probation": {"confirm_trades": 2}, "robustness_thresholds": {"deflated_sharpe_gate_enabled": True}}
    monkeypatch.setattr("forven.strategies.execution_contract.execution_binding",
                        lambda row, **kw: ({"result_id": "validated", "timeframe": "4h", "trade_mode": "long_only"}, None))
    # Use a measured, variable confirmation series and two distinct paper returns.
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id, strategy_id, result_type, symbol, timeframe, metrics_json, config_json)
               VALUES ('validated', 'S1', 'backtest', 'BTC/USDT', '4h', ?, '{}')""",
            (json.dumps({"total_trades": 100}),),
        )
    monkeypatch.setattr("forven.gauntlet.deflated_sharpe.trade_returns_for_row",
                        lambda row, cfg: ([.01, .012, -.001, .02, .007] * 20, {"result_id": row["result_id"]}))
    _priced_trade("S1", direction="short")
    _trade("S1")
    assert not probation.entry_check("S1", custom)["eligible"]
    _trade("S1", tid="second-match")
    with get_db() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=.02 WHERE id='second-match'")
    checked = probation.entry_check("S1", custom)
    assert checked["eligible"]
    assert next(c for c in checked["checks"] if c["key"] == "deflated_sharpe")["ok"]
    with get_db() as conn:
        conn.execute("UPDATE trades SET timeframe='1h'")
    assert probation.entry_check("S1", custom)["confirmation"]["matched"] == 0
    with get_db() as conn:
        conn.execute("UPDATE trades SET timeframe='4h'")
        conn.execute("UPDATE strategies SET stage_changed_at=?", (probation._iso(),))
    assert probation.entry_check("S1", custom)["confirmation"]["matched"] == 0


def test_graduation_records_zero_but_requires_a_profit(env, monkeypatch):
    monkeypatch.setattr("forven.policy.strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "general"}})
    _in_probation(env, trades=9, pnl=0)
    # Isolate count/return from the independent performance triggers.
    monkeypatch.setattr(rules, "demotion_reasons", lambda *a, **kw: [])
    assert not probation.status("S1")["graduation"]["eligible"]
    _trade("S1", execution_type="live", opened_days_ago=0, pnl_usd=0)
    result = probation.status("S1")
    assert result["live"]["live_return_pct"] == 0
    assert result["live"]["live_net_usd"] == 0
    assert not result["graduation"]["eligible"]
    assert [c["key"] for c in result["graduation"]["failing"]] == ["live_result"]


def test_pool_weights_are_separate_from_home_evidence(env, monkeypatch):
    from forven import multi_coin

    monkeypatch.setattr("forven.policy.strategy_container_coins", lambda *args: ["BTC", "ETH"])
    _strategy()
    for _ in range(5):
        _priced_trade("S1", asset="ETH")
    assert multi_coin.pool_by_day([("2026-01-05", 0.01, 0.5)] * 5) == pytest.approx([0.025])
    report = probation.status("S1")["entry"]
    assert report["home_coin"] == "BTC" and report["paper_return_pct"] is None


@pytest.fixture
def ready_to_graduate(env, monkeypatch):
    monkeypatch.setattr("forven.policy.strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "general"}})
    monkeypatch.setattr(
        "forven.strategies.execution_contract.execution_binding",
        lambda row, **kw: ({"result_id": "validated", "timeframe": "4h", "trade_mode": "long_only"}, None),
    )
    _in_probation(env, trades=10)
    with get_db() as conn:
        conn.execute("UPDATE trades SET timeframe='4h' WHERE strategy_id='S1'")
    assert probation.status("S1")["graduation"]["eligible"]


@pytest.mark.parametrize("path", ["manual", "size_100", "watchdog", "pause_resume"])
def test_graduation_cannot_overwrite_committed_pause(ready_to_graduate, monkeypatch, path):
    """Commit a pause on a separate connection after the final eligibility read."""
    check = probation.graduation_check
    pauses = []
    notifications = []
    monkeypatch.setattr(probation, "_notify", lambda *args, kind, **kw: notifications.append(kind))

    def check_then_pause(strategy_id, rec, cfg=None, record=None):
        report = check(strategy_id, rec, cfg, record)
        # The watchdog and status views also check eligibility with a cached record.
        if record is None and report["eligible"] and not pauses:
            with ThreadPoolExecutor(max_workers=1) as pool:
                paused = pool.submit(probation.pause, strategy_id, True, actor="api").result(timeout=10)
                pauses.append(paused["record"]["state"])
                if path == "pause_resume":
                    pool.submit(probation.pause, strategy_id, False, actor="api").result(timeout=10)
        return report

    monkeypatch.setattr(probation, "graduation_check", check_then_pause)
    if path == "watchdog":
        _automation(auto_graduate=True)
        result = probation.tick()
        assert result["graduated"] == []
    else:
        with pytest.raises(probation.ProbationError):
            if path in {"manual", "pause_resume"}:
                probation.graduate("S1", actor="api", confirm="GO LIVE")
            else:
                probation.set_size("S1", 100, actor="api", confirm="GO LIVE")

    assert pauses == [rules.STATE_PAUSED]
    rec = probation.get_record("S1")
    assert rec["size_pct"] == 25
    if path == "pause_resume":
        assert rec["state"] == rules.STATE_ACTIVE
        assert probation.order_scale("S1")[0] == 0.25
    else:
        assert rec["state"] == rules.STATE_PAUSED
        assert probation.order_scale("S1") == (0.0, None)
        assert probation.blocks_new_entries("S1")
    assert "graduated" not in notifications
    assert all(event["event"] != "graduated" for event in rec["history"])


@pytest.mark.parametrize("change", [
    "unchanged", "loss", "incomplete", "validation", "missing_context", "last_slot", "new_demotion",
])
def test_admission_rechecks_paper_evidence_at_commit(admission_env, monkeypatch, change):
    """Exercise the real writer after a correction to the already checked sample."""
    from forven import brain

    _automation(auto_entry=True)
    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", lambda *a: (True, "ok"))
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *a: None)
    _strategy()
    if change == "last_slot":
        from forven.db import kv_set

        cfg = probation.config()
        cfg["probation"]["max_strategies"] = 1
        kv_set("forven:pipeline_thresholds", cfg)
        _strategy("S2", stage="live_graduated")
        with get_db() as conn:
            conn.execute("UPDATE strategies SET symbol='ETH/USDT' WHERE id='S2'")
    for i in range(5):
        _trade("S1", tid=f"paper-{i}")
    checked = probation.entry_check("S1")
    assert checked["eligible"], checked["failing"]
    context = {"version": checked["version"], "size": probation.knobs()["start_size_pct"], "bypassed": []}

    with get_db() as conn:
        if change == "last_slot":
            conn.execute("BEGIN IMMEDIATE")
            probation.record_admission(conn, "S2", actor="test", entered_at=probation._iso(),
                                       size=25, bypassed=[], probation=True)
        elif change == "loss":
            conn.execute("UPDATE trades SET pnl_pct=-0.01, pnl_usd=-1 WHERE strategy_id='S1'")
        elif change == "incomplete":
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.close_incomplete', 1) WHERE id='paper-0'")
        elif change == "validation":
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.validation_result_id', 'old') "
                         "WHERE id='paper-0'")
        elif change == "new_demotion":
            probation._save("S1", conn=conn, state=rules.STATE_DEMOTED, demotion_count=1, last_demoted_at=probation._iso())

    if change == "missing_context":
        context = None
    elif change != "unchanged":
        assert not probation.entry_check("S1")["eligible"]
    result = brain.transition_stage("S1", "live_graduated", actor="probation", probation_entry=True,
                                    probation_context=context)
    with get_db() as conn:
        stage = conn.execute("SELECT stage FROM strategies WHERE id='S1'").fetchone()[0]
        starts = conn.execute("SELECT COUNT(*) FROM strategy_events WHERE strategy_id='S1' "
                              "AND from_state='paper' AND to_state='live_graduated'").fetchone()[0]
    if change == "last_slot":
        assert result["reason_code"] == "probation_capacity"
    if change == "unchanged":
        assert stage == "live_graduated" and starts == 1, result
        assert probation.order_scale("S1")[0] == context["size"] / 100
    else:
        assert stage == "paper" and starts == 0, result
        assert result.get("blocked_reason")
        if change == "new_demotion":
            assert probation.get_record("S1")["state"] == rules.STATE_DEMOTED
        else:
            assert probation.get_record("S1") is None


def _assert_increases_blocked():
    assert not probation.status("S1")["graduation"]["eligible"]
    with pytest.raises(probation.ProbationError):
        probation.set_size("S1", 50, actor="api")
    with pytest.raises(probation.ProbationError):
        probation.graduate("S1", actor="api", confirm="GO LIVE", bypass=True)
    _automation(auto_entry=True, auto_graduate=True)
    out = probation.tick()
    assert out["stepped"] == out["graduated"] == []
    assert probation.get_record("S1")["size_pct"] == 25


@pytest.mark.parametrize("mismatch", ["asset", "timeframe", "direction", "validation"])
def test_live_evidence_requires_matching_contract(ready_to_graduate, mismatch):
    with get_db() as conn:
        if mismatch == "validation":
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.validation_result_id', 'old') "
                         "WHERE execution_type='live'")
        else:
            value = {"asset": "ETH", "timeframe": "1m", "direction": "short"}[mismatch]
            conn.execute(f"UPDATE trades SET {mismatch}=? WHERE execution_type='live'", (value,))
    assert probation.status("S1")["live"]["live_trades"] == 0
    _assert_increases_blocked()


@pytest.mark.parametrize("bad_time", ["malformed", "missing", "reversed"])
def test_unverifiable_live_times_block_increases(ready_to_graduate, bad_time):
    _trade("S1", execution_type="live", opened_days_ago=0, tid="extra", pnl_usd=None)
    with get_db() as conn:
        conn.execute("UPDATE trades SET timeframe='4h' WHERE id='extra'")
        if bad_time == "malformed":
            conn.execute("UPDATE trades SET opened_at='bad' WHERE id='extra'")
        elif bad_time == "missing":
            conn.execute("UPDATE trades SET opened_at=NULL, pnl_usd=1 WHERE id='extra'")
        else:
            conn.execute("UPDATE trades SET opened_at=closed_at, closed_at=opened_at, pnl_usd=1 WHERE id='extra'")
    live = probation.status("S1")["live"]
    assert live["closed_trades"] == 11
    assert live["live_trades"] == 10 and live["unresolved_trades"] == 1
    assert live["live_return_pct"] is None
    _assert_increases_blocked()


def test_live_evidence_preserves_subsecond_probation_boundary(ready_to_graduate):
    """SQLite datetime() rounds both sides to the same second. Only the later entry counts."""
    start = (datetime.now(timezone.utc) - timedelta(minutes=1)).replace(microsecond=500000)
    _trade("S1", execution_type="live", opened_days_ago=0, tid="prior", pnl_usd=None)
    with get_db() as conn:
        conn.execute("UPDATE strategies SET stage_changed_at=? WHERE id='S1'", (start.isoformat(),))
        conn.execute("UPDATE strategy_probation SET entered_at=? WHERE strategy_id='S1'", (start.isoformat(),))
        conn.execute("UPDATE trades SET opened_at=?, timeframe='4h' WHERE id='prior'",
                     ((start - timedelta(microseconds=1)).isoformat(),))
    status = probation.status("S1")
    assert status["live"]["closed_trades"] == 10
    assert status["live"]["unresolved_trades"] == 0
    assert status["graduation"]["eligible"]


@pytest.mark.parametrize("defect", ["duplicate", "incomplete"])
def test_extra_unreconciled_live_trade_blocks_increases(ready_to_graduate, defect):
    _trade("S1", execution_type="live", opened_days_ago=0, tid="extra")
    with get_db() as conn:
        conn.execute("UPDATE trades SET timeframe='4h' WHERE id='extra'")
        if defect == "duplicate":
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.kernel_entry_time', 'same-entry') "
                         "WHERE id='extra' OR id=(SELECT id FROM trades WHERE execution_type='live' AND id!='extra' "
                         "ORDER BY id LIMIT 1)")
        else:
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data, '$.close_incomplete', 1) WHERE id='extra'")
    live = probation.status("S1")["live"]
    assert live["live_trades"] == 10 and live["unresolved_trades"] == 1
    assert live["live_return_pct"] is None
    _assert_increases_blocked()


def test_live_evidence_corrected_during_graduation(ready_to_graduate, monkeypatch):
    check = probation.graduation_check

    def correct_after_check(*args, **kwargs):
        report = check(*args, **kwargs)
        assert report["eligible"]
        with get_db() as conn:
            conn.execute("UPDATE trades SET pnl_usd=NULL WHERE execution_type='live'")
        return report

    monkeypatch.setattr(probation, "graduation_check", correct_after_check)
    with pytest.raises(probation.ProbationError, match="evidence changed"):
        probation.graduate("S1", actor="api", confirm="GO LIVE")
    assert probation.order_scale("S1")[0] == 0.25
    assert probation.get_record("S1")["state"] == rules.STATE_ACTIVE


def test_missing_live_timeframe_requires_reconciliation(ready_to_graduate):
    with get_db() as conn:
        conn.execute("UPDATE trades SET timeframe=NULL WHERE execution_type='live'")
    assert probation.status("S1")["live"]["unresolved_trades"] == 10
    _assert_increases_blocked()
    probation.set_size("S1", 10, actor="api")
    assert probation.order_scale("S1")[0] == 0.1


def test_unverified_timeframe_cannot_hide_measured_losses(env):
    _automation(auto_demote=True)
    _in_probation(env, trades=6, pnl=-3.0)
    with get_db() as conn:
        conn.execute("UPDATE trades SET timeframe=NULL WHERE execution_type='live'")
    report = probation.status("S1")["live"]
    assert report["live_trades"] == 0 and report["live_return_pct"] is None
    assert report["losing_streak"] == 6
    assert report["triggers"]
    assert probation.tick()["demoting"] == ["S1"]


def test_paper_rows_use_both_strategy_indexes_with_legacy_fallback() -> None:
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("""
            CREATE TABLE trades(id TEXT PRIMARY KEY, strategy_id TEXT, strategy TEXT,
                                status TEXT, execution_type TEXT, asset TEXT, closed_at TEXT);
            CREATE INDEX idx_trades_status ON trades(status);
            CREATE INDEX idx_trades_strategy_id ON trades(strategy_id);
            CREATE INDEX idx_trades_strategy ON trades(strategy);
        """)
        conn.executemany(
            "INSERT INTO trades VALUES(?, ?, ?, ?, ?, ?, ?)",
            [
                ("d", "S1", "S1", "CLOSED", "Paper_challenger", "btc", "2026-10-02"),
                ("c", "S1", "S2", "CLOSED", "paper", "BTC", "2026-10-01"),
                ("b", "", "S1", "CLOSED", "PAPER", "BTC", "2026-10-01"),
                ("a", None, "S1", "CLOSED", "paper", "BTC", "2026-10-02"),
                ("conflict", "S2", "S1", "CLOSED", "paper", "BTC", None),
                ("space", " ", "S1", "CLOSED", "paper", "BTC", None),
                ("binary", b"S1", "S1", "CLOSED", "paper", "BTC", None),
                ("live", "S1", "S1", "CLOSED", "live", "BTC", None),
                ("open", "S1", "S1", "OPEN", "paper", "BTC", None),
                ("coin", "S1", "S1", "CLOSED", "paper", "ETH", None),
            ],
        )
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        rows = probation._paper_rows(conn, "S1", "BTC")
        conn.set_trace_callback(None)
        assert [row[0] for row in rows] == ["b", "c", "a", "d"]
        (query,) = statements
        plan = [row[-1] for row in conn.execute("EXPLAIN QUERY PLAN " + query)]
        assert any("strategy_id=?" in line for line in plan)
        assert any("strategy=?" in line for line in plan)


def test_pipeline_recency_uses_only_home_market_matches_and_current_rules(env) -> None:
    from forven.pipeline_explain import explain_pipeline, explain_strategy

    env["pace"] = (1.0, 0.01)
    _strategy()
    _trade("S1", tid="valid", opened_days_ago=7)
    _trade("S1", tid="different", opened_days_ago=1)
    with get_db() as conn:
        conn.execute("UPDATE trades SET asset='ETH' WHERE id='different'")
        last = conn.execute("SELECT closed_at FROM trades WHERE id='valid'").fetchone()["closed_at"]

    for card in (explain_strategy("S1")["strategy"], explain_pipeline()["strategies"][0]):
        evidence = card["evidence"]
        assert evidence["paper"]["last_trade_at"] == last
        assert evidence["probation"]["home_coin"] == "BTC"
        comparisons = {check["metric"]: check for check in card["comparisons"]}
        assert (comparisons["matched_trades"]["current"], comparisons["matched_trades"]["threshold"]) == (1, 2)
        assert (comparisons["paper_days"]["current"], comparisons["paper_days"]["threshold"]) == (10, 21)
        assert comparisons["matched_trades"]["passed"] is False
        assert comparisons["paper_days"]["passed"] is False


def test_pipeline_graduation_counts_qualified_trades_and_reports_unresolved(env, monkeypatch) -> None:
    from forven.pipeline_explain import explain_pipeline, explain_strategy

    monkeypatch.setattr("forven.policy.strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "general"}})
    _in_probation(env, trades=10)
    _trade("S1", execution_type="live", opened_days_ago=0, kernel=False, tid="foreign")
    for card in (explain_strategy("S1")["strategy"], explain_pipeline()["strategies"][0]):
        assert card["pipeline_stage"] == "probation"
        evidence = card["evidence"]["probation"]
        assert (evidence["live_trades"], evidence["unresolved_trades"]) == (10, 1)
        assert card["promotable"] is False
        assert card["next_action"]["key"] == "reconcile_trades"
        assert card["blockers"][0]["code"] == "unresolved_live_trades"
        comparisons = {check["metric"]: check for check in card["comparisons"]}
        assert comparisons["live_trades"]["passed"] is True
        assert comparisons["live_return_pct"]["current"] is None
        assert comparisons["live_return_pct"]["passed"] is None


def test_pipeline_unavailable_and_paused_probation_cannot_appear_ready_for_full_size(env, monkeypatch) -> None:
    from forven.pipeline_explain import explain_strategy

    monkeypatch.setattr("forven.policy.strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "general"}})
    _in_probation(env, trades=10)
    eligible = explain_strategy("S1")["strategy"]
    assert eligible["promotable"] is True
    assert eligible["next_action"]["key"] == "review_graduation"
    probation.pause("S1", True, actor="api")
    paused = explain_strategy("S1")["strategy"]
    assert paused["promotable"] is False
    assert paused["next_action"]["key"] == "review_probation"
    assert "paused" in paused["gate_reason"]

    def unavailable(*args, **kwargs) -> None:
        raise RuntimeError("Unavailable")

    monkeypatch.setattr(probation, "live_record", unavailable)
    unknown = explain_strategy("S1")["strategy"]
    assert unknown["pipeline_stage"] == "probation"
    assert unknown["promotable"] is False
    assert unknown["evidence"]["probation"]["live_trades"] is None
    assert any(b["code"] == "probation_unavailable" for b in unknown["blockers"])


def test_pipeline_records_a_missing_rebuild_as_repairable_evidence(env, monkeypatch) -> None:
    from forven.pipeline_explain import explain_strategy

    _strategy()
    for _ in range(5):
        _trade("S1")
    monkeypatch.setattr(probation, "backtest_returns", lambda sid, cfg, **kw: ([], {}))
    monkeypatch.setattr(probation, "backtest_rebuild_state", lambda sid: {"state": "failed", "attempts": 2})
    report = explain_strategy("S1")["strategy"]
    assert report["status"] == "waiting_evidence"
    assert report["promotable"] is False
    assert report["next_action"]["key"] == "run_backtest"
    assert report["blockers"][0]["kind"] == "evidence"
    assert report["blockers"][0]["code"] == "backtest_rebuild_failed"
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM gate_rejections").fetchone()[0] == 0


def test_pipeline_ignores_future_watchdog_evidence_without_writing_a_replacement(env) -> None:
    from forven.db import kv_set
    from forven.pipeline_explain import explain_pipeline

    _strategy()
    future = (probation._now() + timedelta(hours=3)).isoformat()
    stored = {
        "checked_at": future,
        "rules": probation._ready_rules(probation.knobs()),
        "format": probation.READY_FORMAT,
        "strategies": [{"strategy_id": "S1", "eligible": True, "failing": [], "checked_at": future}],
    }
    kv_set(probation.READY_KV_KEY, stored)
    card = explain_pipeline()["strategies"][0]
    assert card["status"] == "waiting_evidence"
    assert card["promotable"] is False
    assert card["evidence"]["probation"]["matched"] == 0
    assert kv_get(probation.READY_KV_KEY) == stored


@pytest.mark.parametrize("path", ["graduate", "full_size", "almost_full", "next_step"])
def test_operator_cannot_jump_size_or_graduation_thresholds(env, monkeypatch, path):
    monkeypatch.setattr("forven.policy.strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "general"}})
    _in_probation(env, trades=4)
    before = probation.status("S1")
    assert before["max_size_pct"] == 25 and not before["size_increase_block"]
    assert [(c["key"], c["bypassable"]) for c in before["graduation"]["failing"]] == [("live_trades", False)]
    with pytest.raises(probation.ProbationError, match="4 of 10 live trades|25%"):
        if path == "graduate":
            probation.graduate("S1", actor="api", confirm="GO LIVE", bypass=True)
        else:
            size = {"full_size": 100, "almost_full": 99.99, "next_step": 50}[path]
            probation.set_size("S1", size, actor="api", confirm="GO LIVE")
    assert probation.get_record("S1") == before["record"]


def test_protective_trigger_blocks_increases_but_allows_reductions(ready_to_graduate, monkeypatch):
    live_record = probation.live_record

    def triggered(*args, **kwargs):
        return {**live_record(*args, **kwargs), "triggers": [{"label": "Active drawdown trigger"}]}

    monkeypatch.setattr(probation, "live_record", triggered)
    report = probation.status("S1")
    assert report["max_size_pct"] == 25
    assert "Active drawdown trigger" in report["size_increase_block"]
    assert [(c["key"], c["bypassable"]) for c in report["graduation"]["failing"]] == [("no_triggers", False)]
    with pytest.raises(probation.ProbationError, match="Active drawdown trigger"):
        probation.graduate("S1", actor="api", confirm="GO LIVE", bypass=True)
    for size in (None, 40):
        with pytest.raises(probation.ProbationError, match="Active drawdown trigger"):
            probation.set_size("S1", size, actor="api")
    probation.set_size("S1", 10, actor="api")
    assert probation.get_record("S1")["size_pct"] == 10


def test_paused_probation_allows_reduction_but_no_manual_increase(env):
    _in_probation(env, trades=5)
    probation.pause("S1", True, actor="api")
    assert "paused" in probation.status("S1")["size_increase_block"]
    with pytest.raises(probation.ProbationError, match="paused"):
        probation.set_size("S1", 40, actor="api")
    probation.set_size("S1", 10, actor="api")
    assert probation.get_record("S1")["size_pct"] == 10
    probation.pause("S1", False, actor="api")
    assert probation.status("S1")["max_size_pct"] == 50


def test_graduation_rechecks_threshold_after_concurrent_change(ready_to_graduate, monkeypatch):
    from forven.db import kv_set

    check = probation.graduation_check

    def raced(*args, **kwargs):
        decision = check(*args, **kwargs)
        assert decision["eligible"]
        cfg = probation.config()
        cfg["probation"]["graduate_trades"] = 20
        kv_set("forven:pipeline_thresholds", cfg)
        return decision

    monkeypatch.setattr(probation, "graduation_check", raced)
    with pytest.raises(probation.ProbationError, match="Live evidence changed"):
        probation.graduate("S1", actor="api", confirm="GO LIVE")
    assert probation.get_record("S1")["state"] == "active"


@pytest.mark.parametrize("key", ["start_size_pct", "step_size_pct"])
def test_legacy_full_probation_size_never_authorizes_a_raise(env, monkeypatch, key):
    _in_probation(env, trades=5)
    cfg = probation.config()
    cfg["probation"][key] = 100
    monkeypatch.setattr(probation, "config", lambda: cfg)
    assert probation.status("S1")["max_size_pct"] == 25
    with pytest.raises(probation.ProbationError, match="below 100%"):
        probation.set_size("S1", 99, actor="api")
    probation.set_size("S1", 15, actor="api")
    assert probation.get_record("S1")["size_pct"] == 15


@pytest.mark.dsr_gate_default
@pytest.mark.parametrize("marker", ["paper_test_simulation", "forced_test_signal"])
def test_simulated_trades_cannot_supply_the_last_confirmation_or_cost_coverage(
    env, marker: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy.save_pipeline_config({"robustness_thresholds": {"deflated_sharpe_gate_enabled": True}})
    _strategy()
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id, strategy_id, result_type, symbol, timeframe, metrics_json, config_json)
               VALUES ('validated', 'S1', 'backtest', 'BTC/USDT', '4h', ?, '{}')""",
            (json.dumps({"total_trades": 100}),),
        )
    monkeypatch.setattr("forven.gauntlet.deflated_sharpe.trade_returns_for_row",
                        lambda row, cfg: ([.01, .012, -.001, .02, .007] * 20, {"result_id": row["result_id"]}))
    for i in range(4):
        _trade("S1", tid=f"real-{i}")
    with get_db() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=.02 WHERE id='real-1'")
    _trade("S1", execution_type="paper_challenger", tid="T-SIM")
    first = probation.entry_check("S1")
    assert first["eligible"] and first["confirmation"]["matched"] == 5, first["failing"]
    assert next(c for c in first["checks"] if c["key"] == "deflated_sharpe")["ok"]
    with get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_set(signal_data, ?, 1) WHERE id='T-SIM'", (f"$.{marker}",))
    check = probation.entry_check("S1")
    assert not check["eligible"] and check["confirmation"]["matched"] == 4
    assert check["version"] != first["version"]
    from forven.policy import paper_forward_record
    record = paper_forward_record("S1", probation._strategy_row("S1")["stage_changed_at"])
    assert record.retirement_edge("S1", 4)["trades"] == 4
    assert record.retirement_edge("S1", 5) is None
    _trade("S1", execution_type="paper_challenger", tid="T-REAL")
    recovered = probation.entry_check("S1")
    assert recovered["eligible"] and recovered["confirmation"]["matched"] == 5


def test_flat_paper_sits_before_holdout(env, monkeypatch) -> None:
    _strategy()
    for _ in range(5):
        _trade("S1")
    with get_db() as conn:
        conn.execute("UPDATE trades SET net_pnl_pct=0")
    draws = []
    monkeypatch.setattr("forven.policy.holdout_gate_reason",
                        lambda sid, *, submit, stage: draws.append(submit))
    report = probation.entry_check("S1", submit_holdout=True)
    assert [failure["key"] for failure in report["failing"]] == ["paper_breakeven"]
    assert draws == [False]


@pytest.mark.parametrize("case", ["flat", "loss", "dollar_loss", "margin_loss"])
def test_step_and_full_size_require_positive_margin_and_cash(ready_to_graduate, monkeypatch, case) -> None:
    monkeypatch.setattr(rules, "demotion_reasons", lambda *a, **kw: [])
    with get_db() as conn:
        if case in {"flat", "loss"}:
            conn.execute("UPDATE trades SET pnl_usd=? WHERE execution_type='live'", (0 if case == "flat" else -0.01,))
        else:
            size, loss = (100, -10) if case == "dollar_loss" else (0.01, -1)
            conn.execute("UPDATE trades SET size=?, pnl_usd=? WHERE id='T5'", (size, loss))
    report = probation.status("S1")
    if case == "dollar_loss":
        assert report["live"]["live_return_pct"] > 0 > report["live"]["live_net_usd"]
    if case == "margin_loss":
        assert report["live"]["live_return_pct"] < 0 < report["live"]["live_net_usd"]
    assert not report["graduation"]["eligible"]
    assert report["max_size_pct"] == 25
    with pytest.raises(probation.ProbationError, match="positive"):
        probation.set_size("S1", 50, actor="api")
    with pytest.raises(probation.ProbationError, match="positive"):
        probation.graduate("S1", actor="api", confirm="GO LIVE")
    _automation(auto_entry=True, auto_graduate=True)
    result = probation.tick()
    assert result["stepped"] == result["graduated"] == []
    assert probation.get_record("S1")["size_pct"] == 25
    probation.set_size("S1", 10, actor="api")


@pytest.mark.parametrize("defect", ["future", "forced_test_signal", "paper_test_simulation", "funding_complete",
                                     "validation_timeframe", "kernel_managed"])
def test_invalid_live_closes_never_earn_size(ready_to_graduate, defect) -> None:
    with get_db() as conn:
        if defect == "future":
            conn.execute("UPDATE trades SET closed_at=? WHERE id='T5'", ((NOW + timedelta(days=1)).isoformat(),))
        else:
            value = {"funding_complete": False, "validation_timeframe": "1h", "kernel_managed": "false"}.get(defect, True)
            conn.execute("UPDATE trades SET signal_data=json_set(signal_data, ?, json(?)) WHERE id='T5'",
                         ("$." + defect, json.dumps(value)))
    report = probation.status("S1")
    assert not report["graduation"]["eligible"]
    assert report["live"]["unresolved_trades"] == 1
    assert report["live"]["live_net_usd"] is None
    assert report["max_size_pct"] == 25


def test_insufficient_breadth_cannot_earn_full_size(ready_to_graduate, monkeypatch) -> None:
    monkeypatch.setattr("forven.policy.strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "too_few"}})
    assert [c["key"] for c in probation.status("S1")["graduation"]["failing"]] == ["breadth"]
    _automation(auto_graduate=True)
    assert not probation.tick()["graduated"]


def test_graduation_rechecks_breadth_before_commit(ready_to_graduate, monkeypatch) -> None:
    original = probation.graduation_check

    def race(*args, **kwargs) -> dict:
        report = original(*args, **kwargs)
        with get_db() as conn:
            conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES ('forven:breadth:S1',?)",
                         (json.dumps({"status": "running"}),))
        return report

    monkeypatch.setattr(probation, "graduation_check", race)
    with pytest.raises(probation.ProbationError, match="evidence changed"):
        probation.graduate("S1", actor="api", confirm="GO LIVE")
    assert probation.get_record("S1")["size_pct"] == 25


@pytest.mark.parametrize("stage", ["live", "deployed", "live_graduated"])
def test_automatic_graduation_respects_a_locked_size_and_live_aliases(ready_to_graduate, stage) -> None:
    with get_db() as conn:
        conn.execute("UPDATE strategies SET stage=?", (stage,))
    probation.set_size("S1", 15, actor="api")
    _automation(auto_entry=True, auto_graduate=True)
    assert not probation.tick()["graduated"]
    assert probation.status("S1")["in_probation"]
    assert probation.get_record("S1")["size_pct"] == 15
    probation.set_size("S1", None, actor="api")
    assert probation.tick()["graduated"] == ["S1"]


def test_account_room_rechecked_at_the_new_weight(ready_to_graduate, monkeypatch) -> None:
    weights = []

    def limited(conn, sid, candidate_weight=None) -> str | None:
        weights.append(candidate_weight)
        return "account full" if candidate_weight >= 0.5 else None

    monkeypatch.setattr("forven.exchange.risk.go_live_refusal", limited)
    report = probation.status("S1")
    assert report["max_size_pct"] == 25
    assert report["size_increase_block"] == "account full"
    assert not report["graduation"]["eligible"]
    with pytest.raises(probation.ProbationError, match="account full"):
        probation.set_size("S1", 50, actor="api")
    with pytest.raises(probation.ProbationError, match="account full"):
        probation.graduate("S1", actor="api", confirm="GO LIVE")
    _automation(auto_entry=True, auto_graduate=True)
    result = probation.tick()
    assert not result["stepped"] and not result["graduated"]
    assert {0.5, 1.0}.issubset(weights)
    assert probation.get_record("S1")["size_pct"] == 25
    probation.set_size("S1", 15, actor="api")


def test_pinned_returns_can_protect_but_never_earn_an_increase(ready_to_graduate, monkeypatch) -> None:
    calls = []

    def load(sid, cfg, *, confirmation=None) -> tuple[list[float], dict]:
        calls.append(confirmation)
        if confirmation is not None:
            return [], {"reason": "confirmation_unavailable"}
        return list(BACKTEST), {"result_id": "more-favorable", "pinned": True}

    monkeypatch.setattr(probation, "backtest_returns", load)
    report = probation.status("S1")
    assert calls[0]["result_id"] == "validated" and calls[1] is None
    assert report["live"]["backtest_source"]["protection_only"]["result_id"] == "more-favorable"
    assert report["live"]["drawdown_limit_pct"] is not None
    assert report["live"]["limits_unmeasured"]
    _assert_increases_blocked()


def test_graduation_rechecks_the_accepted_reference_under_lock(ready_to_graduate, monkeypatch) -> None:
    reference = ["accepted"]
    monkeypatch.setattr(probation, "_confirmation_reference", lambda sid, contract: reference)
    check = probation.graduation_check

    def correction(*args, **kwargs) -> dict:
        result = check(*args, **kwargs)
        assert result["eligible"]
        reference[0] = "corrected"
        return result

    monkeypatch.setattr(probation, "graduation_check", correction)
    with pytest.raises(probation.ProbationError, match="evidence changed"):
        probation.graduate("S1", actor="api", confirm="GO LIVE")
    assert probation.get_record("S1")["size_pct"] == 25


@pytest.mark.parametrize("home", ["missing", "losing", "disputed"])
def test_legacy_pool_cannot_raise_size_or_graduate_on_other_markets(
    ready_to_graduate: object, monkeypatch: pytest.MonkeyPatch, home: str,
) -> None:
    from forven.paper_integrity import increase_hold
    from forven.portfolio import pool_access

    rec = probation.get_record("S1")
    with get_db() as conn:
        conn.executemany(
            "INSERT INTO strategy_events(strategy_id,from_state,to_state,created_at) VALUES ('S1',?,?,?)",
            [("gauntlet", "paper", (NOW - timedelta(days=10)).isoformat()),
             ("paper", "live_graduated", rec["entered_at"])],
        )
        conn.execute("UPDATE trades SET asset='ETH' WHERE execution_type='paper'")
        if home == "losing":
            conn.execute("UPDATE trades SET asset='BTC',pnl_pct=-0.01 WHERE id='T0'")
        if home == "disputed":
            conn.execute("""UPDATE trades SET asset='BTC',closed_at=opened_at,
                signal_data=json_set(signal_data,'$.late_entry',1,'$.close_reason','take_profit') WHERE id='T0'""")
        code = {"missing": "missing", "losing": "nonpositive", "disputed": "unresolved"}[home]
        assert increase_hold(conn, "S1").startswith(code + "_home")
        monkeypatch.setattr(pool_access, "_checked_contract",
                            lambda *a: ({"kind": "retained", "size_pct": 100}, {}))
        with pytest.raises(ValueError, match="fresh"):
            pool_access.permission(conn, "S1")
    _assert_increases_blocked()
    assert probation.entry_permission("S1")[1] == 0.25
    probation.set_size("S1", 20, actor="api")
    assert probation.get_record("S1")["size_pct"] == 20
    with get_db() as conn:
        # Later closes and approvals cannot retrospectively qualify a pooled start.
        conn.execute("UPDATE trades SET asset='BTC',closed_at=? WHERE id='T1'", (rec["entered_at"],))
        assert increase_hold(conn, "S1")
        conn.execute("UPDATE trades SET asset='BTC',pnl_pct=0.02 WHERE id='T2'")
        assert bool(increase_hold(conn, "S1")) == (home == "disputed")
