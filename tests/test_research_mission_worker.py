"""Real offline worker, evidence, publication, lease loss and crash boundaries."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Barrier

import pytest

from forven import db
from forven.research_missions import (
    authority, budgets, execution, experiments, ledger, policy, queries, repository as repo, worker,
)
from forven.research_missions.models import Blocked, MissionError
from tests.mission_helpers import act, enable, scalar, start


@pytest.fixture(autouse=True)
def profile(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch)


def test_offline_comparison_closes_with_a_verified_negative_result() -> None:
    assert not worker.has_work()
    mission = start()
    assert worker.has_work()
    assert worker.process_one()
    finished = queries.detail(mission["id"])
    assert finished["state"] == "completed", finished["reason"]
    experiment, = finished["experiments"]
    assert experiment["conclusion"] == "contradicted"
    report = experiment["report"]
    assert report["preview_trials"] == 2 and report["simulation_count"] == 4
    assert report["proposed"]["trades"] >= 30 and report["control"]["trades"] >= 30
    assert report["difference_pp"] < 0 and "Synthetic" in finished["summary"]
    assert len({e["reference"] for e in experiment["evidence"] if e["kind"] == "preview"}) == 4
    assert finished["usage"] == {
        "cost_microusd": 0, "pending_microusd": 0, "tokens": 16, "pending_tokens": 0, "experiments": 1,
    }
    assert finished["attempts"][0]["status"] == "completed"
    assert scalar("SELECT status FROM agent_tasks WHERE id=?", finished["attempts"][0]["task_id"]) == "done"
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1
    for table in ("strategies", "backtest_results", "gauntlet_workflows"):
        assert scalar(f"SELECT COUNT(*) FROM {table}") == 0
    assert not worker.has_work() and not worker.process_one()


class _PowerLoss(BaseException):
    """Bypass ordinary exception handling to interrupt the process after a durable effect."""


def _age_lease() -> None:
    with db.get_db_immediate() as conn:
        assert conn.execute(
            "UPDATE research_attempts SET lease_until='2020-01-01T00:00:00.000000+00:00' WHERE lease IS NOT NULL",
        ).rowcount == 1


def _claim() -> authority.Lease:
    with db.get_db_immediate() as conn:
        claim = worker._take(conn)
        assert isinstance(claim, authority.Lease)
        return claim


def test_restart_after_commit_competing_workers_only_one_owner() -> None:
    mission = start()
    db.init_db()
    barrier = Barrier(2, timeout=15)

    def claim() -> bool | authority.Lease:
        barrier.wait()
        with db.get_db_immediate() as conn:
            return worker._take(conn)

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: claim(), range(2)))
    owners = [lease for lease in results if isinstance(lease, authority.Lease)]
    assert len(owners) == 1 and False in results
    lease = owners[0]
    assert lease.task_id == mission["attempts"][0]["task_id"]
    assert not worker.has_work()
    with db.get_db_immediate() as conn, pytest.raises(Blocked, match="frozen"):
        authority.check(conn, lease, policy.now())
    with pytest.raises(Blocked):
        execution._start_preview(lease, "undeclared")
    assert not scalar("SELECT COUNT(*) FROM research_evidence")
    assert not scalar("SELECT COUNT(*) FROM agent_model_calls")
    assert not scalar("SELECT COUNT(*) FROM research_experiments WHERE consumed_at IS NOT NULL")


def test_old_lease_cannot_publish_or_replace_the_winner() -> None:
    mission = start()
    lease = _claim()
    _age_lease()
    assert worker.process_one() and worker.has_work()
    replacement = _claim()
    assert replacement.attempt_id != lease.attempt_id and replacement.task_id != lease.task_id
    with pytest.raises(authority.LostLease):
        execution._publish(lease, "bad", {})
    with pytest.raises(authority.LostLease):
        budgets.confirm(lease)
    worker._stop(lease, Blocked("stale", "A stale worker."))
    current = queries.detail(mission["id"])
    assert current["state"] == "active"
    assert [a["status"] for a in current["attempts"]] == ["interrupted", "running"]
    _age_lease()
    assert worker.process_one() and not worker.has_work()
    assert queries.detail(mission["id"])["state"] == "blocked"


def test_provider_send_interrupted_before_receipt_blocks_even_after_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    mission = start()
    sent = []

    def send(call_id: str, *args: object, **kwargs: object) -> None:
        # A separate writer succeeds during the simulated call. No surrounding lock.
        with db.get_db_immediate(timeout_seconds=.2) as conn:
            row = conn.execute("SELECT * FROM research_reservations WHERE id=?", (call_id,)).fetchone()
            assert row["state"] == "dispatched" and row["max_tokens"] == 16
        sent.append(call_id)
        raise _PowerLoss

    monkeypatch.setattr(budgets, "_offline_response", send)
    with pytest.raises(_PowerLoss):
        worker.process_one()
    db.init_db()
    _age_lease()
    assert worker.process_one() and not worker.has_work()
    held = queries.detail(mission["id"])
    assert held["state"] == "blocked" and held["reservations"][0]["state"] == "held"
    assert held["usage"]["pending_tokens"] == 16 and held["usage"]["experiments"] == 0
    assert not scalar("SELECT COUNT(*) FROM agent_model_calls")
    with pytest.raises(MissionError):
        act(held, "resume")
    with pytest.raises(MissionError):
        act(held, "reconcile", reason="Look up the receipt.", reservation_id=sent[0])
    assert not worker.process_one() and len(sent) == 1


def test_crash_with_provider_receipt_requires_reconciliation_then_exact_reuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mission = start()

    def power_loss(*args: object, **kwargs: object) -> None:
        raise _PowerLoss

    with monkeypatch.context() as patch:
        patch.setattr(budgets, "record_response", power_loss)
        with pytest.raises(_PowerLoss):
            worker.process_one()
    _age_lease()
    assert worker.process_one()
    held = queries.detail(mission["id"])
    assert held["state"] == "blocked" and held["usage"]["pending_tokens"] == 16
    reservation = held["reservations"][0]
    resolved = act(held, "reconcile", reservation_id=reservation["id"], reason="Inspect the saved receipt.")
    assert resolved["state"] == "blocked" and not worker.has_work()
    assert resolved["usage"]["tokens"] == 16 and resolved["usage"]["pending_tokens"] == 0
    act(resolved, "resume")
    monkeypatch.setattr(budgets, "_offline_response", lambda *_a, **_k: pytest.fail("duplicate provider request"))
    assert worker.process_one()
    result = queries.detail(mission["id"])
    assert result["state"] == "completed" and len(result["reservations"]) == 1
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1


def test_verified_preview_survives_worker_loss_and_is_not_reexecuted(monkeypatch: pytest.MonkeyPatch) -> None:
    mission = start()
    original = execution._record
    observed = []

    def interrupt(lease: authority.Lease, digest: str, receipt: dict) -> None:
        observed.append(receipt["preview_id"])
        original(lease, digest, receipt)
        if len(observed) == 2:
            raise _PowerLoss

    monkeypatch.setattr(execution, "_record", interrupt)
    with pytest.raises(_PowerLoss):
        worker.process_one()
    before = queries.detail(mission["id"])
    assert before["usage"]["experiments"] == 1 and before["usage"]["tokens"] == 16
    db.init_db()
    _age_lease()
    assert worker.process_one() and worker.process_one()
    result = queries.detail(mission["id"])
    assert result["state"] == "completed"
    assert [a["status"] for a in result["attempts"]] == ["interrupted", "completed"]
    assert result["usage"] == before["usage"]
    assert result["experiments"][0]["plan_digest"] == before["experiments"][0]["plan_digest"]
    assert len(observed) == len(set(observed)) == 4
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1
    assert scalar("SELECT COUNT(*) FROM research_evidence WHERE kind='preview_started'") == 4


def test_no_proof_of_completion_blocks_blind_replay(monkeypatch: pytest.MonkeyPatch) -> None:
    mission = start()

    def interrupt(*args: object) -> None:
        raise _PowerLoss

    monkeypatch.setattr(execution, "_record", interrupt)
    with pytest.raises(_PowerLoss):
        worker.process_one()
    _age_lease()
    assert worker.process_one() and not worker.has_work()
    current = queries.detail(mission["id"])
    assert current["state"] == "blocked" and current["experiments"][0]["reason"] == "preview_unknown"
    assert current["usage"]["experiments"] == 1
    assert act(current, "resume")["state"] == "blocked"
    assert not worker.has_work() and scalar("SELECT COUNT(*) FROM agent_tasks") == 1


@pytest.mark.parametrize("action", ["pause", "cancel", "amend", "disable", "expire"])
def test_stop_while_preview_in_flight_fences_the_next_effect(
    monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    mission = start()
    original = execution._record
    ids = []

    def stop(lease: authority.Lease, digest: str, receipt: dict) -> None:
        ids.append(receipt["preview_id"])
        current = queries.detail(mission["id"])
        if action == "disable":
            monkeypatch.delenv("FORVEN_RESEARCH_MISSIONS")
        elif action == "expire":
            monkeypatch.setattr(policy, "now", lambda: mission["limits"]["deadline"])
        else:
            changes = {"limits": {**mission["limits"], "max_tokens": 8}} if action == "amend" else {}
            requested = act(current, action, reason="Inspect the first result.", **changes)
            assert requested["pending_stops"] == 1 and "resume" not in requested["allowed_actions"]
            with pytest.raises(MissionError):
                act(requested, "resume")
        original(lease, digest, receipt)

    with monkeypatch.context() as patch:
        patch.setattr(execution, "_record", stop)
        assert worker.process_one()
    current = queries.detail(mission["id"])
    expected = {"pause": "paused", "cancel": "cancelled", "amend": "blocked", "disable": "blocked", "expire": "expired"}
    assert current["state"] == expected[action] and current["pending_stops"] == 0
    assert not worker.has_work() and len(ids) == 1
    assert current["usage"]["tokens"] == 16 and current["usage"]["experiments"] == 1
    assert current["experiments"][0]["report"] is None
    if action == "pause":
        resumed = act(current, "resume")
        assert resumed["attempts"][0]["task_id"] == mission["attempts"][0]["task_id"]
        assert worker.process_one()
        final = queries.detail(mission["id"])
        assert final["state"] == "completed" and final["usage"] == current["usage"]
        assert scalar("SELECT COUNT(*) FROM research_evidence WHERE kind='preview_started'") == 4
    if action == "amend":
        assert act(current, "resume")["state"] == "blocked"
        assert not worker.has_work()


def test_cancel_after_send_preserves_late_usage_and_starts_no_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    mission = start()
    original = budgets._offline_response

    def cancel(*args: object, **kwargs: object) -> dict:
        result = act(mission, "cancel", reason="Stop at the provider boundary.")
        assert result["pending_stops"] == 1 and result["usage"]["pending_tokens"] == 16
        return original(*args, **kwargs)

    monkeypatch.setattr(budgets, "_offline_response", cancel)
    monkeypatch.setattr(experiments, "execute", lambda *_a, **_k: pytest.fail("unexpected tool"))
    assert worker.process_one()
    result = queries.detail(mission["id"])
    assert result["state"] == "cancelled" and result["pending_stops"] == 0
    assert result["usage"]["tokens"] == 16 and result["usage"]["experiments"] == 0


def test_missing_input_preserves_attempt_without_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    mission = start(source="local")

    def missing(**kwargs: object) -> None:
        raise Blocked("data_gap", "Missing selection data.")

    monkeypatch.setattr(experiments, "prepare", missing)
    assert worker.process_one()
    blocked = queries.detail(mission["id"])
    assert blocked["state"] == "blocked" and blocked["attempts"][0]["failure_class"] == "data_gap"
    assert not blocked["reservations"] and not blocked["usage"]["experiments"]
    assert blocked["experiments"][0]["conclusion"] == "untested"
    assert act(blocked, "close", reason="No further testing.")["state"] == "completed"


def test_frozen_declaration_and_receipts_are_immutable() -> None:
    mission = start()
    lease = _claim()
    plan, digest = execution._load(lease)
    stored = queries.experiment(lease.experiment_id)
    assert stored["plan_digest"] == experiments.plan_digest(plan) == digest
    assert stored["plan"] == plan
    assert stored["state"] == "declared" and stored["scope"]["objective"] == mission["objective"]
    assert not queries.detail(mission["id"])["reservations"]
    for sql in (
        "UPDATE research_experiments SET plan_json='{}'", "UPDATE research_experiments SET cutoff=NULL",
        "UPDATE research_experiments SET claim='another question'", "DELETE FROM research_evidence",
    ):
        with pytest.raises(sqlite3.IntegrityError), db.get_db_immediate() as conn:
            conn.execute(sql)
    with pytest.raises(Blocked):
        execution._start_preview(lease, digest)
    assert not scalar("SELECT COUNT(*) FROM research_experiments WHERE consumed_at IS NOT NULL")


def test_no_false_completion_on_substituted_result(monkeypatch: pytest.MonkeyPatch) -> None:
    mission = start()
    original = experiments.execute

    def swap(*args: object, **kwargs: object) -> dict:
        result = original(*args, **kwargs)
        return {**result, "conclusion": "supported_in_scope", "difference_pp": 999}

    monkeypatch.setattr(experiments, "execute", swap)
    assert worker.process_one()
    current = queries.detail(mission["id"])
    assert current["state"] == "blocked" and current["experiments"][0]["reason"] == "invalid_result"
    assert current["experiments"][0]["report"] is None
    assert not scalar("SELECT COUNT(*) FROM strategies")


def test_duplicate_experiment_boundary_cannot_overspend() -> None:
    mission = start()
    lease = _claim()
    _, digest = execution._load(lease)
    budgets.confirm(lease)
    ready = Barrier(2, timeout=10)

    def start_preview() -> str:
        ready.wait()
        try:
            execution._start_preview(lease, digest)
        except Blocked as exc:
            return exc.code
        return "started"

    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(lambda _: start_preview(), range(2)))
    assert sorted(outcomes) == ["preview_unknown", "started"]
    assert queries.detail(mission["id"])["usage"]["experiments"] == 1
    assert scalar("SELECT COUNT(*) FROM research_evidence WHERE kind='preview_started'") == 1
    with db.get_db_immediate() as conn, pytest.raises(Blocked) as exhausted:
        ledger.check_capacity(conn, repo.get(conn, mission["id"]), experiments=1)
    assert exhausted.value.code == "experiment_limit"


@pytest.mark.parametrize("hold", ["pending_approval", "denied", "unknown_tool"])
def test_lost_owner_cannot_leave_a_hold_behind_on_the_previous_task(hold: str) -> None:
    mission = start()
    lease = _claim()
    task = mission["attempts"][0]
    if hold == "unknown_tool":
        db.kv_set(db.agent_checkpoint_key(lease.task_id), {"intent": "unconfirmed"})
    else:
        with db.get_db_immediate() as conn:
            conn.execute(
                """INSERT INTO approvals(approval_type,target_type,target_id,status,created_at,updated_at)
                   VALUES ('task_approval','task',?,?,?,?)""",
                (task["task_display_id"], hold, policy.now(), policy.now()),
            )
    _age_lease()
    assert worker.process_one() and not worker.has_work()
    current = queries.detail(mission["id"])
    assert current["state"] == "blocked" and len(current["attempts"]) == 1
    assert act(current, "resume")["state"] == "blocked" and not worker.has_work()
    assert scalar("SELECT COUNT(*) FROM agent_tasks") == 1
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 0


@pytest.mark.parametrize("stop", ["cancel", "crash", "missing_price"])
def test_unsent_allocation_released_only_with_proof(
    monkeypatch: pytest.MonkeyPatch, stop: str,
) -> None:
    from forven import cost_pricing

    mission = start()
    original = budgets._authorize_send

    def interrupt(lease: authority.Lease, call: object) -> None:
        assert queries.detail(mission["id"])["reservations"][0]["state"] == "reserved"
        if stop == "crash":
            raise _PowerLoss
        if stop == "cancel":
            act(mission, "cancel", reason="Stop now.")
        else:
            monkeypatch.setattr(cost_pricing, "resolve_rate", lambda *_: None)
        original(lease, call)

    with monkeypatch.context() as patch:
        patch.setattr(budgets, "_authorize_send", interrupt)
        patch.setattr(budgets, "_offline_response", lambda *_a, **_k: pytest.fail("unexpected send"))
        if stop == "crash":
            with pytest.raises(_PowerLoss):
                worker.process_one()
            _age_lease()
        assert worker.process_one()
    checked = queries.detail(mission["id"])
    assert checked["usage"]["pending_tokens"] == checked["usage"]["tokens"] == 0
    assert checked["reservations"][0]["state"] == "released"
    assert scalar("SELECT state FROM agent_call_reservations") == "released"
    assert scalar("SELECT dispatched_at FROM research_reservations") is None
    assert not scalar("SELECT COUNT(*) FROM agent_model_calls")
    if stop == "crash":
        assert worker.process_one()
        result = queries.detail(mission["id"])
        assert result["state"] == "completed" and result["usage"]["tokens"] == 16
        assert [r["state"] for r in result["reservations"]] == ["released", "settled"]


@pytest.mark.parametrize("change", ["diagnostic", "fee"])
def test_recheck_entire_report_and_prices_before_publication(
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    mission = start()
    original = experiments.execute

    def inject(*args: object, **kwargs: object) -> dict:
        report = original(*args, **kwargs)
        if change == "diagnostic":
            report["measurements"]["double_cost"]["proposed"]["later"]["net_pct"] = 123456
        else:
            db.kv_set("forven:settings", {"backtest_fee_bps": 14.5})
        return report

    monkeypatch.setattr(experiments, "execute", inject)
    assert worker.process_one()
    result = queries.detail(mission["id"])
    assert result["state"] == "blocked" and result["experiments"][0]["report"] is None
    assert result["experiments"][0]["reason"] == ("invalid_result" if change == "diagnostic" else "inputs_changed")


def test_positive_profile_limit_applies_without_holding_own_unsent_free_request() -> None:
    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 1})
    mission = start()
    assert worker.process_one()
    assert queries.detail(mission["id"])["state"] == "completed"
    assert scalar("SELECT capped FROM agent_call_reservations") == 1
