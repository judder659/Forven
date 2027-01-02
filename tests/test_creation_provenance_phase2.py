"""Paired discovery attribution and trial recovery using only local journal rows and synthetic bars."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from forven import strategy_creation as creation
from forven.agents import tools_backtesting as tools
from forven.backtesting import register_backtesting_strategy
from forven.db import agent_checkpoint_key, get_db, kv_delete, kv_get, kv_set
from forven.strategies import backtest
from tests.test_creation_declaration import _declare, challenge as challenge


def _journal(
    task_id: int, call_id: str, provider: str, model: str, stamp: datetime, *,
    state: str = "settled", agent: str = creation.CREATION_AGENT_ID,
) -> None:
    with get_db() as conn:
        fields = (call_id, task_id, agent, provider, model, stamp.isoformat())
        conn.execute(
            """INSERT INTO agent_call_reservations
               (id,task_id,agent_id,provider,model_id,requested_at,capped,state,updated_at)
               VALUES (?,?,?,?,?,?,0,?,?)""", (*fields, state, stamp.isoformat()),
        )
        if state == "settled":
            conn.execute(
                """INSERT INTO agent_model_calls
                   (id,task_id,agent_id,provider,model_id,created_at,input_tokens,output_tokens,cost_usd,estimated_cost_usd)
                   VALUES (?,?,?,?,?,?,10,1,0.01,0.01)""", fields,
            )


def _author(plan: creation.DiscoveryPlan) -> tuple[str | None, str | None]:
    with get_db() as conn:
        provider, model = conn.execute(
            "SELECT origin_model,origin_model_id FROM hypotheses WHERE id=?", (plan.hypothesis_id,),
        ).fetchone()
    return provider, model


def test_active_author_survives_settlement_and_resume(challenge: dict) -> None:
    task_id = challenge["task"]["id"]
    now = datetime.now(timezone.utc)
    _journal(task_id, "earlier", "prior", "old", now - timedelta(seconds=1))
    _journal(task_id, "author", "claude-code", "author-model", now, state="pending")
    plan = _declare(challenge)
    assert _author(plan) == ("claude-code", "author-model")
    with get_db() as conn:
        conn.execute("UPDATE agent_call_reservations SET state='settled' WHERE id='author'")
        conn.execute(
            """INSERT INTO agent_model_calls
               SELECT id,task_id,agent_id,provider,model_id,10,1,0,0,requested_at
               FROM agent_call_reservations WHERE id='author'""",
        )
        conn.execute("UPDATE agent_tasks SET started_at=? WHERE id=?", (datetime.now(timezone.utc).isoformat(), task_id))
    _journal(task_id, "resumed", "other", "review-model", datetime.now(timezone.utc))
    assert _author(creation.require_declared_idea(challenge["ref"])) == ("claude-code", "author-model")
    with get_db() as conn:
        conn.execute("UPDATE hypotheses SET origin_model_id='replacement' WHERE id=?", (plan.hypothesis_id,))
    with pytest.raises(ValueError, match="changed"):
        creation.require_declared_idea(challenge["ref"])


@pytest.mark.parametrize("case", [
    "settled", "tied", "multiple", "held", "wrong_agent", "empty_model", "old_claim", "conflicting_checkpoint",
])
def test_author_requires_one_identifiable_caller(challenge: dict, case: str) -> None:
    task_id = challenge["task"]["id"]
    now = datetime.now(timezone.utc)
    challenge["idea"].update(origin_model="invented", origin_model_id="invented")
    _journal(task_id, "earlier", "prior", "old", now if case == "tied" else now - timedelta(microseconds=1))
    if case in {"settled", "tied"}:
        _journal(task_id, "next", "current", "new", now)
    else:
        _journal(
            task_id, "next", "claude-code", "" if case == "empty_model" else "new", now,
            state="held" if case == "held" else "pending",
            agent="other" if case == "wrong_agent" else creation.CREATION_AGENT_ID,
        )
        if case == "multiple":
            _journal(task_id, "another", "claude-code", "other", now, state="pending")
        if case == "old_claim":
            with get_db() as conn:
                conn.execute("UPDATE agent_tasks SET started_at=? WHERE id=?", ((now + timedelta(seconds=1)).isoformat(), task_id))
        if case == "conflicting_checkpoint":
            kv_set(agent_checkpoint_key(task_id), {"inflight": True, "provider": "other", "model_id": "other"})
    assert _author(_declare(challenge)) == (("current", "new") if case == "settled" else (None, None))


def _check_cold_read(db: Path, ref: str) -> None:
    """A fresh interpreter gets only this test's database, without a task context or worker."""
    root = db.parent.parent
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "LANG") if key in os.environ}
    env.update(
        HOME=str(root), USERPROFILE=str(root), TMPDIR=str(root), TEMP=str(root), TMP=str(root),
        FORVEN_HOME=str(db.parent), FORVEN_DATA_DIR=str(root / "data"), FORVEN_REPO_RESULTS_DIR=str(root / "results"),
        FORVEN_EXECUTION_MODE="paper", FORVEN_ALLOW_MAINNET="0", FORVEN_ALLOW_PROPR_LIVE="0",
        PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1",
    )
    program = """
import sys
from pathlib import Path
from forven.db import FORVEN_DB
if FORVEN_DB != Path(sys.argv[1]) or not FORVEN_DB.is_file():
    raise RuntimeError("Unexpected database")
from forven.strategy_creation import discovery_provenance
try:
    discovery_provenance(sys.argv[2])
except ValueError as exc:
    if "trial" not in str(exc):
        raise
else:
    raise RuntimeError("Missing ledger went undetected")
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(db), ref], env=env, cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2500:]


def test_restart_refuses_inconsistent_trial_history(
    challenge: dict, forven_db: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = _declare(challenge)
    ref = challenge["ref"]
    report = json.loads(tools._tool_run_backtest(challenge["request"]))
    assert report["ok"]
    key = creation._preview_ledger_key(plan.study)
    assert creation.discovery_provenance(ref)["preview_trials"] == 2
    frozen, ledger = kv_get(plan.key), kv_get(key)
    digest, = ledger

    def blocked() -> None:
        with pytest.raises(ValueError, match="trial"):
            creation.discovery_provenance(ref)
        assert "trial" in tools._tool_run_backtest(challenge["request"])
        assert "trial" in creation.declared_registration_error(ref, plan.hypothesis_id)

    kv_delete(key)
    with get_db() as conn:
        conn.execute("UPDATE agent_tasks SET status='blocked' WHERE id=?", (plan.task_id,))
    _check_cold_read(forven_db, ref)
    with get_db() as conn:
        conn.execute("UPDATE agent_tasks SET status='running' WHERE id=?", (plan.task_id,))
    with monkeypatch.context() as patch:
        patch.setattr(backtest, "backtest_strategy", lambda **kwargs: pytest.fail("repeated preview"))
        blocked()
        for damaged in ({digest: 1}, {"f" * 64: 2}, {digest: 2.0}, {digest: 2, "extra": 1}):
            kv_set(key, damaged)
            blocked()
        kv_set(key, ledger)
        kv_set(plan.key, {k: v for k, v in frozen.items() if k != "measurement"})
        blocked()
        kv_set(plan.key, frozen)
        assert json.loads(tools._tool_run_backtest(challenge["request"])) == report

    registration = creation.verify_challenge_registration(
        ref, hypothesis_id=plan.hypothesis_id, kind="rule_engine", params=report["prototype_params"],
        market=plan.market, timeframe="4h", parent_strategy_id=None, stage="quick_screen",
    )
    assert creation.discovery_provenance(ref)["preview_trials"] == 3
    assert kv_get(key) == {**ledger, registration["digest"]: 1}
    kv_set(key, ledger)
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kwargs: pytest.fail("repeated preview"))
    blocked()


def _original_receipt(current: dict) -> dict:
    """Reproduce the first Phase 2 format, including the old leg and registration shapes."""
    old = deepcopy(current)
    del old["experiment"]["funding_source"]
    old["plan_digest"] = creation.design.fingerprint(old["experiment"])
    measurement = old["measurement"]
    del measurement["attempt"], measurement["preview_digest"]
    for leg in measurement["completed_legs"]:
        recorded = measurement["report"]["markets"][leg["market"]][leg["scenario"]][leg["variant"]]
        for period in ("early", "later"):
            for sample in (leg["observation"][period], recorded[period]):
                sample["trades"] += sample.pop("marked_open")
    measurement["digest"] = creation.design.fingerprint(measurement["report"])
    if "registration_preview" in old:
        receipt = old["registration_preview"]
        del receipt["inputs_stamp"], receipt["symbols"]
    return old


@pytest.mark.parametrize("registered", [False, True])
def test_original_completed_comparison_is_read_only_history(
    challenge: dict, monkeypatch: pytest.MonkeyPatch, registered: bool,
) -> None:
    plan = _declare(challenge)
    ref = challenge["ref"]
    report = json.loads(tools._tool_run_backtest(challenge["request"]))
    assert report["ok"]
    sid = None
    if registered:
        monkeypatch.setattr("forven.gauntlet.store.create_or_get_workflow", lambda **kw: {"id": 11})
        monkeypatch.setattr("forven.gauntlet.settings.build_settings_snapshot", lambda: {})
        result = register_backtesting_strategy({
            "name": "Assigned filter", "type": "rule_engine", "symbol": plan.market, "timeframe": "4h",
            "hypothesis_id": plan.hypothesis_id, "params": report["prototype_params"],
        }, worker_task=(creation.CREATION_AGENT_ID, ref))
        sid = result["strategy_id"]

    current = kv_get(plan.key)
    old = _original_receipt(current)
    key = creation._preview_ledger_key(plan.study)
    ledger = kv_get(key)
    prior = creation.discovery_provenance(ref)
    assert prior["preview_trials"] == (3 if registered else 2)
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kw: pytest.fail("repeated historical preview"))
    kv_set(plan.key, old)
    assert creation.discovery_provenance(ref, strategy_id=sid) == {**prior, "plan_digest": old["plan_digest"]}
    assert "funding source" in creation.declared_registration_error(ref, plan.hypothesis_id)
    assert "funding source" in tools._tool_run_backtest(challenge["request"])
    assert kv_get(plan.key) == old and kv_get(key) == ledger

    def refused(record: dict) -> None:
        kv_set(plan.key, record)
        with pytest.raises(ValueError, match="trial|frozen discovery experiment"):
            creation.discovery_provenance(ref, strategy_id=sid)

    # Losing fields from a current record cannot make it a historical receipt.
    refused({**old, "experiment": current["experiment"], "plan_digest": current["plan_digest"]})
    refused({**old, "plan_digest": current["plan_digest"]})
    refused({**old, "experiment": {**old["experiment"], "funding_source": None}})
    observed = old["measurement"]
    for change in ({"attempt": None}, {"preview_digest": None}, {"state": "incomplete"},
                   {"completed_legs": observed["completed_legs"][:-1]}, {"digest": "0" * 64}):
        refused({**old, "measurement": {**observed, **change}})
    damaged = deepcopy(old)
    damaged["measurement"]["completed_legs"][0]["observation"]["later"]["net_pct"] = -12345
    refused(damaged)
    if registered:
        receipt = old["registration_preview"]
        for change in ({"strategy_id": "wrong"}, {"state": "running"}, {"digest": "0" * 64},
                       {"inputs_stamp": None}, {"symbols": None}):
            refused({**old, "registration_preview": {**receipt, **change}})
    pair = creation._paired_key(plan.task_id)
    kv_set(pair, list(reversed(kv_get(pair))))
    refused(old)
    kv_set(pair, [plan.market, plan.study["peer"]])
    kv_delete(key)
    refused(old)
    kv_set(key, {current["measurement"]["preview_digest"]: 1})
    refused(old)
