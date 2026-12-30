"""Only explicit approval can attach existing developer work to canonical validation."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from forven import db, research_contract, strategy_creation
from forven.gauntlet import store
from forven.research_missions import (
    candidate, commands, execution, experiment_inputs, experiments, policy, queries, worker,
)
from forven.research_missions.models import MissionError
from tests.mission_experiment_candidate import seed_candidate
from tests.mission_helpers import act, create, decision, draft, enable, scalar, start
from tests.test_data_next_readiness import _stream, _write
from tests.test_data_next_readiness import consumer_index as consumer_index
from tests.test_data_next_readiness import lake_root as lake_root

SID = "S00012"
CUTOFF = "2026-01-01T00:00:00+00:00"


@pytest.fixture
def favorable_lake(lake_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A second, favorable relative performance control, still entirely offline."""
    enable(monkeypatch)
    monkeypatch.setattr(policy, "now", lambda: "2026-12-29T01:02:03.000000+00:00")
    monkeypatch.setattr(
        research_contract, "research_holdout_settings", lambda *_a, **_k: {"roll": "manual", "cutoff": "2026-01-01"},
    )
    monkeypatch.setattr("forven.research_holdout.unsealed", lambda *_a, **_k: pytest.fail("unexpected protected test"))
    inputs = experiment_inputs.resolve_inputs(market="BTC/USDT", timeframe="4h", source="local", as_of=policy.now())
    start_date = pd.Timestamp(inputs["start"]) - inputs["warmup"] * experiment_inputs.STEP
    end_date = pd.Timestamp(inputs["end"])
    ticks = pd.date_range(start_date, end_date, freq="4h")
    rng = np.random.default_rng(20261229)
    volume = rng.integers(100, 1000, size=len(ticks))
    noise = rng.integers(-60, 61, size=len(ticks))
    prices = np.empty(len(ticks))
    prices[0] = 25_000
    for i in range(1, len(ticks)):
        trend = np.sign(prices[i - 2] - prices[i - 44]) if i >= 44 else 0
        prices[i] = prices[i - 1] + noise[i] + trend * (34 if volume[i - 1] > 775 else -13)
    opening = np.r_[prices[0], prices[:-1]]
    frame = pd.DataFrame({
        "timestamp": ticks, "open": opening, "high": np.maximum(opening, prices) + 10,
        "low": np.minimum(opening, prices) - 10, "close": prices, "volume": volume,
    })
    _write(lake_root / "ohlcv" / "BTC-USDT" / "4h.parquet", frame,
           meta={b"forven_source": b"binanceusdm", b"forven_market": b"perp"})
    _stream(lake_root, "funding/BTC-USDT/history.parquet", "funding_rate", start_date.floor("8h"),
            end_date, freq="8h", value=.00001)


@pytest.fixture
def registration(favorable_lake: None) -> str:
    with db.get_db_immediate() as conn:
        return seed_candidate(conn, strategy_id=SID, cutoff=CUTOFF)


def _await(mission: dict) -> dict:
    assert worker.process_one()
    result = queries.detail(mission["id"])
    assert result["state"] == "awaiting_decision", (result["reason"], result["summary"])
    assert result["handoff"] is None and "handoff" in result["allowed_actions"]
    return result


def _recorded_comparison(
    plan: dict, *, expected_digest: str, completed: list[dict], boundary: Callable[[], None],
    record_preview: Callable[[dict], None],
    primary: tuple[tuple[float, int], tuple[float, int]] = ((1.1, 38), (.8, 38)),
) -> dict:
    """Four recorded observations to exercise queue fault paths without repeating the full engine."""
    previews = list(completed)
    for index in range(len(previews), 4):
        boundary()
        net_pct, closes = primary[index % 2]
        receipt = experiments._receipt(expected_digest, index, {
            "early": {"net_pct": .5, "trades": 45, "marked_open": 0},
            "later": {"net_pct": net_pct, "trades": closes, "marked_open": 0},
            "later_vs_market_and_trend": {"n_days": 6, "insufficient_reason": "Recorded control."},
        })
        record_preview(receipt)
        previews.append(receipt)
    return experiments.report_from_receipts(plan, previews, expected_digest)


@pytest.mark.parametrize("closes,conclusion", [(42, "contradicted"), (12, "inconclusive")])
def test_reference_receipts_close_once_without_registration(
    favorable_lake: None, monkeypatch: pytest.MonkeyPatch, closes: int, conclusion: str,
) -> None:
    """Exercise the plan's recorded observations through a real local declaration and worker."""
    monkeypatch.setattr(experiments, "execute", partial(_recorded_comparison, primary=((.8, closes), (1.1, 45))))
    mission = start(source="local", limits={
        "max_experiments": 2, "max_tokens": 100_000, "max_cost_microusd": 10_000_000,
        "deadline": "2026-12-31T01:02:03.000000+00:00",
    })
    assert worker.process_one() and not worker.has_work()
    result = queries.detail(mission["id"])
    assert result["state"] == "completed" and result["handoff"] is None
    experiment, = result["experiments"]
    assert experiment["conclusion"] == conclusion
    assert experiment["report"]["difference_pp"] == -.3
    assert experiment["report"]["proposed"] == {"trades": closes, "marked_open": 0, "net_pct": .8}
    assert experiment["report"]["control"] == {"trades": 45, "marked_open": 0, "net_pct": 1.1}
    assert result["usage"] == {
        "experiments": 1, "tokens": 16, "pending_tokens": 0, "cost_microusd": 0, "pending_microusd": 0,
    }
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1
    assert scalar("SELECT COUNT(DISTINCT reference) FROM research_evidence WHERE kind='preview'") == 4
    for table in ("strategies", "backtest_results", "gauntlet_workflows"):
        assert scalar(f"SELECT COUNT(*) FROM {table}") == 0


def test_real_support_requires_explicit_handoff_and_survives_loss_after_commit(
    registration: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    decision_pending = _await(start(source="local", strategy_id=registration))
    assert scalar("SELECT COUNT(*) FROM gauntlet_workflows") == 0
    report = decision_pending["experiments"][0]["report"]
    assert report["difference_pp"] > 0 and report["proposed"]["trades"] >= 30
    assert report["control"]["trades"] >= 30
    original = candidate.submit
    calls = []

    def lost_response(*args: Any, **kwargs: Any) -> None:
        result = original(*args, **kwargs)
        calls.append(result["workflow_id"])
        raise TimeoutError("after commit")

    monkeypatch.setattr(candidate, "submit", lost_response)
    cmd = decision(decision_pending, "handoff", reason="Request separate canonical validation.")
    accepted = commands.execute(decision_pending["id"], cmd)
    assert accepted == commands.execute(decision_pending["id"], cmd)
    assert accepted["state"] == "completed" and accepted["handoff"]["status"] == "accepted"
    assert accepted["handoff"]["strategy_id"] == SID and [accepted["handoff"]["workflow_id"]] == calls
    assert accepted["handoff"]["report_id"] in {e["id"] for e in accepted["experiments"][0]["evidence"]}
    assert scalar("SELECT stage FROM strategies") == "quick_screen"
    assert scalar("SELECT status FROM gauntlet_workflows") == "pending"
    assert scalar("SELECT COUNT(*) FROM gauntlet_steps WHERE attempt_count>0") == 0
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1
    assert scalar("SELECT COUNT(*) FROM strategies") == 1
    assert strategy_creation.discovery_provenance("T00012", strategy_id=SID)["preview_trials"] == 2
    with pytest.raises(MissionError):
        act(accepted, "handoff", reason="No second workflow.")
    assert len(calls) == 1


@pytest.mark.parametrize("fault", ["cancel", "approval", "registration", "lost_data", "disabled"])
def test_operator_and_scope_rechecked_before_or_inside_queue_writer(
    registration: str, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    monkeypatch.setattr(experiments, "execute", _recorded_comparison)
    awaiting = _await(start(source="local", strategy_id=registration))
    original = candidate.submit

    def race(*args: Any, **kwargs: Any) -> dict:
        if fault == "cancel":
            act(awaiting, "cancel", reason="Withdraw before acceptance.")
        elif fault == "approval":
            db.insert_approval("task_approval", payload={"task_id": awaiting["attempts"][0]["task_id"]})
        elif fault == "registration":
            with db.get_db_immediate() as conn:
                conn.execute("UPDATE strategies SET params='{}' WHERE id=?", (SID,))
        elif fault == "disabled":
            monkeypatch.delenv("FORVEN_RESEARCH_MISSIONS")
        return original(*args, **kwargs)

    if fault == "lost_data":
        def missing(*args: Any, **kwargs: Any) -> None:
            raise experiment_inputs.ExperimentBlocked("data_gap", "The registered data is no longer available.")

        monkeypatch.setattr(experiments, "load_inputs", missing)
    monkeypatch.setattr(candidate, "submit", race)
    with pytest.raises(MissionError):
        act(awaiting, "handoff", reason="Review eligibility.")
    assert scalar("SELECT COUNT(*) FROM gauntlet_workflows") == 0
    assert scalar("SELECT COUNT(*) FROM research_handoffs") == 0
    assert scalar("SELECT COUNT(*) FROM research_commands WHERE operation='handoff'") == 0
    assert not queries.detail(awaiting["id"])["handoff"]


def test_revised_question_pins_prior_evidence_and_carries_every_observed_trial(
    registration: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    options = {**draft()["limits"], "max_tokens": 32, "max_experiments": 2}
    active = start(source="local", strategy_id=registration, limits=options)
    other = act(create(source="local", strategy_id=registration), "start")
    assert other["state"] == "blocked" and not other["attempts"]
    original = execution._publish

    def pause(*args: Any) -> None:
        act(active, "pause")
        original(*args)

    monkeypatch.setattr(experiments, "execute", _recorded_comparison)
    with monkeypatch.context() as patch:
        patch.setattr(execution, "_publish", pause)
        assert worker.process_one()
    paused = queries.detail(active["id"])
    assert paused["state"] == "paused" and paused["usage"]["experiments"] == 1
    db.kv_set("forven:settings", {"backtest_fee_bps": 14.5})
    revised = act(paused, "amend", reason="Check different costs.", objective="Test the filter with updated costs.")
    awaiting = _await(act(revised, "resume"))
    previous, latest = awaiting["experiments"]
    prior = [r["id"] for r in previous["evidence"] if r["kind"] == "preview"]
    assert len(prior) == 4 and queries.experiment(latest["id"])["plan"]["prior_evidence_ids"] == prior
    assert awaiting["usage"]["experiments"] == 2 and awaiting["usage"]["tokens"] == 32
    workflow = store.create_or_get_workflow(strategy_id=registration)
    accepted = act(awaiting, "handoff", reason="Request the existing workflow.")
    assert accepted["handoff"]["workflow_id"] == workflow["id"]
    assert strategy_creation.discovery_provenance("T00012", strategy_id=SID)["preview_trials"] == 4
    assert scalar("SELECT COUNT(*) FROM gauntlet_workflows") == 1


def test_resume_rechecks_a_changed_registration_before_spend(
    registration: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    active = start(source="local", strategy_id=registration)
    original = execution._load

    def pause(*args: Any) -> tuple[dict, str]:
        declaration = original(*args)
        act(active, "pause")
        return declaration

    with monkeypatch.context() as patch:
        patch.setattr(execution, "_load", pause)
        assert worker.process_one()
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE strategies SET params='{}' WHERE id=?", (registration,))
    paused = queries.detail(active["id"])
    assert paused["state"] == "paused" and paused["experiments"][0]["plan_digest"]
    stopped = act(paused, "resume")
    assert stopped["state"] == "blocked" and not worker.has_work()
    assert not stopped["reservations"] and stopped["usage"]["experiments"] == 0


def test_same_display_id_after_reset_is_a_different_registration(
    registration: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(experiments, "execute", _recorded_comparison)
    old = _await(start(source="local", strategy_id=registration))
    first = act(old, "handoff", reason="Record the first workflow.")
    db.factory_reset([k for k in db.FACTORY_RESET_CATEGORIES if k not in {"pipeline_data", "agent_task_history"}])
    assert not scalar("SELECT COUNT(*) FROM gauntlet_workflows")
    with db.get_db_immediate() as conn:
        seed_candidate(conn, strategy_id=registration, cutoff=CUTOFF)
        conn.execute("UPDATE strategies SET created_at='2026-02-01T00:00:00Z'")
    matching = _await(start(source="local", strategy_id=registration))
    second = act(matching, "handoff", reason="Verify the replacement registration.")
    assert second["handoff"]["workflow_id"] != first["handoff"]["workflow_id"]
    assert strategy_creation.discovery_provenance("T00012", strategy_id=SID)["preview_trials"] == 2
    saved = queries.detail(first["id"])["experiments"][0]["evidence"]
    assert all(item["missing_reason"] for item in saved if item["kind"] in {"strategy", "workflow"})


def test_draft_history_after_replacement_does_not_link_a_different_candidate(registration: str) -> None:
    cancelled = act(create(source="local", strategy_id=registration), "cancel", reason="No comparison required.")
    assert not cancelled["strategy_missing_reason"]
    db.factory_reset([k for k in db.FACTORY_RESET_CATEGORIES if k not in {"pipeline_data", "agent_task_history"}])
    with db.get_db_immediate() as conn:
        seed_candidate(conn, strategy_id=registration, cutoff=CUTOFF)
    assert queries.detail(cancelled["id"])["strategy_missing_reason"]
