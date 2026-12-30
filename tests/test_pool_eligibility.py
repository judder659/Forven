"""The incumbent evidence projection is read-only and never sufficient by itself."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from decimal import Decimal as D
from typing import Any

import pytest

from forven import probation
from forven.portfolio import pool_eligibility as eligibility
from forven.portfolio import pool_lifecycle as life
from forven.portfolio import pool_paper as paper
from forven.portfolio.examples import T
from forven.portfolio.ledger import Conflict
from forven.portfolio.models import Batch, identity
from forven.portfolio.ownership import Account, provision
from forven.portfolio.pool_models import Settings
from forven.portfolio.schema import install
from forven.robustness import engine
from tests.pool_fixtures import make_batch


def bound(
    monkeypatch: pytest.MonkeyPatch,
    *,
    verdict: str = "pass",
    result: str | None = "holdout-1",
    bad: str | None = None,
    version: str | None = "fresh",
) -> tuple[Batch, Settings, str, dict[str, Any]]:
    b, s = make_batch(stage="select", equity="4000", cap=".01")
    i = b.intents[0]
    raw = {
        "result_id": i.result_revision,
        "asset": "BTC",
        "timeframe": i.timeframe,
        "params_hash": "params-v1",
        "execution_identity": {"source": "source-v1"},
        "engine_version": "engine-v1",
        "execution_model": "shared_kernel",
        "initial_capital": 4000,
        "trade_mode": "long_only",
        "leverage": 1,
        "execution_controls": {
            "sizing_mode": "fraction",
            "risk_per_trade": 0.01,
            "stop_loss_pct": 5.0,
            "take_profit_pct": 20.0,
        },
    }
    checks = [
        {"key": k, "ok": k != bad}
        for k in (
            "engine_fresh",
            "execution_verified",
            "backtest_trades",
            "paper_confirmation",
            "paper_breakeven",
            "held_back",
            "robustness",
            "deflated_sharpe",
            "stage",
            "edge_covers_costs",
            "live_admission",
            "source_reconciliation",
        )
    ]
    basis = eligibility.capture(
        "S1",
        raw,
        "BTC",
        checks,
        2.999,
        2.0,
        {"coverage": None, "trades": 0},
        2.0,
        10,
        True,
    )
    assert basis
    report = {
        "strategy_id": "S1",
        "version": "fresh",
        "eligible": True,
        "pool_basis": basis,
    }

    def read(name: str, **options: bool) -> dict[str, Any]:
        assert name == "S1" and options == {
            "submit_holdout": False,
            "submit_holdout_when_clear": False,
        }
        return report

    monkeypatch.setattr(probation, "entry_check", read)
    monkeypatch.setattr(probation, "_strategy_row", lambda _: {"id": "S1"})
    monkeypatch.setattr(probation, "_binding", lambda _: (raw, None))
    monkeypatch.setattr(probation, "admission_version", lambda _: version)
    monkeypatch.setattr(
        engine,
        "holdout_state",
        lambda _sid, *, check_budget: {"state": verdict, "result_id": result},
    )
    monkeypatch.setattr(
        engine, "ensure_holdout", lambda *_: pytest.fail("new holdout was requested")
    )
    return b, s, i.intent_id, report


@pytest.mark.parametrize(
    "verdict,result,expected",
    [
        ("pass", "r", "pass"),
        ("pass", None, "review"),
        ("exempt", None, "exempt"),
        ("off", None, "review"),
        ("fail", "r", "failed"),
        ("budget_exhausted", None, "review"),
        ("running", None, "pending"),
        ("missing", None, "missing"),
    ],
)
def test_actual_seal_required_even_when_label_passes(
    monkeypatch: pytest.MonkeyPatch, verdict: str, result: str | None, expected: str
) -> None:
    b, s, key, _ = bound(monkeypatch, verdict=verdict, result=result)
    check = eligibility.assess(b, s, key, T)
    assert check.prerequisites.sealed == expected
    assert (
        check.facts.accepted_pace == D("2.999")
        and check.prerequisites.current_policy_pass
    )


def test_changed_reference_failed_robustness_and_renamed_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    b, s, key, _ = bound(monkeypatch, bad="robustness")
    out = eligibility.assess(b, s, key, T)
    assert not out.prerequisites.current_policy_pass and out.prerequisites.blockers == (
        "robustness",
    )
    b, s, key, _ = bound(monkeypatch, version="corrected")
    with pytest.raises(Conflict, match="incumbent_evidence_changed"):
        eligibility.assess(b, s, key, T)
    t = s.requests[key]
    altered = t.model_copy(
        update={"contract": t.contract.model_copy(update={"risk_per_trade": D(".009")})}
    )
    with pytest.raises(Conflict, match="sizing_contract_changed"):
        eligibility.assess(b, s.model_copy(update={"requests": {key: altered}}), key, T)


def test_prospective_decision_requires_prior_scored_exact_binding_and_current_rights(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    b, s, key, report = bound(monkeypatch)
    i = b.intents[0]
    a = eligibility.assess(b, s, key, T)
    spec = paper.Tracking(
        strategy=i.strategy_id,
        result=i.result_revision,
        asset=i.asset,
        timeframe=i.timeframe,
        source=a.facts.source,
        engine=a.facts.engine,
        family=i.family,
        contract=identity(s.requests[key].contract),
        pace=a.facts.accepted_pace,
        bound_ms=T - 18 * paper.DAY,
        started_ms=T - 15 * paper.DAY,
        promotion_evidence=True,
        policy=paper.PaperPolicy.preset(),
    )
    with closing(sqlite3.connect(":memory:")) as conn:
        install(conn)
        conn.execute("BEGIN IMMEDIATE")
        w = provision(
            conn,
            Account(network="simulation", owner=b.snapshot.scope.wallet),
            identity(b.policy, s.limits),
            T - 16 * paper.DAY,
            T + paper.DAY,
        )
        binding = paper.register(conn, w.account, spec)
        for e in (
            paper.Sample(event_id="a", kind="coverage", start_ms=spec.start, at_ms=T),
            paper.Sample(
                event_id="b",
                kind="signal",
                cycle="trade",
                at_ms=T - 200,
                market="BTC",
                reference=binding,
            ),
            paper.Sample(
                event_id="c",
                kind="settled",
                cycle="trade",
                at_ms=T - 50,
                market="BTC",
                reference=binding,
                flat=True,
                reconciled=True,
                costs_complete=True,
                net_equity_return=".01",
                net_margin_return=".01",
            ),
        ):
            paper.record(conn, w.account, binding, e, T)
        args = (conn, w, a, binding, b, s, key)
        rights = life.Access(
            scope=w.account,
            binding=binding,
            policy=identity(b.policy, s.limits),
            mandate="pilot",
            effective_ms=T - 10,
            expires_ms=T + 10000,
            gate_revision="rights",
            blockers=(),
            entry_allowed=True,
            authorized_tiers=(".25",),
            normal_allowed=False,
            graduation_allowed=False,
            demotion_allowed=False,
        )
        assert not eligibility.qualification(*args, T).qualified
        with pytest.raises(Conflict):
            eligibility.access(*args, rights, T)
        assert eligibility.qualification(*args, T, commit=True).qualified
        access = eligibility.access(*args, rights, T)
        assert (
            access.expires_ms == a.expires_ms
            and access.gate_revision != rights.gate_revision
        )
        assert not access.normal_allowed and not access.graduation_allowed
        assert life.enroll(conn, w, access, a.prerequisites, D(50), T).stage == "select"
        with pytest.raises(Conflict, match="stale"):
            eligibility.access(*args, rights, a.expires_ms)
        before = conn.total_changes
        shown = eligibility.progress(conn, w.account, [report], T)["S1"]
        assert (
            shown["observed_ms"] == 15 * paper.DAY
            and shown["target_trips"] == 1
            and shown["tracked_trips"] == 1
        )
        assert eligibility.progress(conn, "other", [report], T) == {}
        report["pool_basis"]["source"] = "another"
        assert (
            not eligibility.progress(conn, w.account, [report], T)
            and before == conn.total_changes
        )


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"stop": D("95000.01")}, "stop_rule_changed"),
        ({"stop": D("94999")}, "stop_rule_changed"),
        ({"target": D(120001)}, "target_rule_changed"),
        ({"target": None}, "target_rule_changed"),
    ],
)
def test_an_approved_binding_cannot_change_the_pre_rounding_exit_distance(
    monkeypatch: pytest.MonkeyPatch, change: dict[str, D | None], reason: str
) -> None:
    b, s, key, _ = bound(monkeypatch)
    signal = b.intents[0].model_copy(update=change)
    with pytest.raises(Conflict, match=reason):
        eligibility.assess(b.model_copy(update={"intents": (signal,)}), s, key, T)


def test_exact_rule_and_direction_must_be_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    b, s, key, _ = bound(monkeypatch)
    raw, _ = probation._binding({})
    signal, terms = b.intents[0], s.requests[key]
    with pytest.raises(Conflict, match="direction"):
        eligibility.validate_signal(dict(raw, trade_mode="short_only"), terms, signal)
    for change in ({"time_stop_bars": 3}, {"trailing_stop_pct": 5}):
        record = dict(raw, execution_controls={**raw["execution_controls"], **change})
        with pytest.raises(Conflict, match="exit_rule_unverified"):
            eligibility.validate_signal(record, terms, signal)
    with pytest.raises(Conflict, match="unbound_exit"):
        eligibility.validate_signal(
            raw, terms.model_copy(update={"partial_exits": (D(".5"),)}), signal
        )
    atr = dict(
        raw,
        execution_controls={
            **raw["execution_controls"],
            "sizing_mode": "atr",
            "atr_stop_multiplier": 2,
        },
    )
    with pytest.raises(Conflict, match="fallback"):
        eligibility.validate_signal(atr, terms, signal)
    eligibility.validate_signal(
        atr, terms.model_copy(update={"atr_fallback": D(".05")}), signal
    )
    eligibility.validate_signal(
        atr,
        terms,
        signal.model_copy(update={"atr": D(2500), "atr_ms": signal.cutoff_ms}),
    )
    with pytest.raises(Conflict, match="atr_unavailable"):
        eligibility.validate_signal(
            atr,
            terms,
            signal.model_copy(update={"atr": D(2500), "atr_ms": signal.cutoff_ms + 1}),
        )


def test_current_bound_kernel_defaults_and_nested_sizing_never_rewrite_the_result() -> None:
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION
    from forven.strategies import sizing
    from forven.strategies.execution_contract import parameter_identity

    def baseline(params: dict) -> dict:
        return {
            "execution_controls": None, "execution_model": "shared_kernel",
            "execution_identity": {"source": "recorded"}, "runtime_type": "test_strategy",
            "result_id": "recorded", "version": 2, "engine_version": BACKTEST_ENGINE_VERSION,
            "params": params, "params_hash": parameter_identity("test_strategy", params),
        }

    raw = baseline({"stop_loss_pct": 84, "risk_per_trade": 0.99})
    original = identity(raw)
    assert eligibility.contract_controls(raw) == sizing.default_controls()
    assert identity(raw) == original
    nested = {"sizing_mode": "fraction", "risk_per_trade": 0.01, "stop_loss_pct": 3}
    a = baseline({"execution_profile": nested})
    assert eligibility.contract_controls(a) == sizing.normalize_execution_controls(nested)
    override = {"sizing_mode": "atr", "atr_stop_multiplier": 3}
    assert eligibility.contract_controls(dict(a, execution_controls=override)) == sizing.normalize_execution_controls(override)
    for invalid in [
        dict(a, params={}), dict(a, engine_version=BACKTEST_ENGINE_VERSION - 1), dict(a, paper_only=True),
        dict(a, execution_controls={}), dict(a, execution_controls=""),
        dict(a, execution_controls={"sizing_mode": "invalid"}), dict(a, execution_identity={}),
        baseline({"execution_profile": None}), baseline({"execution_profile": {"sizing_mode": "unsupported"}}),
        baseline({"execution_profile": {**nested, "risk_per_trade": -1}}),
        {k: v for k, v in raw.items() if k != "execution_controls"},
    ]:
        with pytest.raises(Conflict):
            eligibility.contract_controls(invalid)

