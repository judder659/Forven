"""Last-slot races use synthetic charged receipts. No routable model participates."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import sqlite3
from threading import Barrier
from uuid import uuid4

import pytest

from forven import agent_billing, billing_guard, cost_pricing, db
from forven.agent_context import BillingHold
from forven.research_missions import budgets, ledger, policy, queries, repository as repo
from forven.research_missions.models import Blocked, MissionError
from tests.mission_helpers import act, create, draft, enable, scalar, start

USD = 1_000_000


@pytest.fixture(autouse=True)
def profile(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch)


def _allocate(mission: dict, *, tokens: int, micros: int, now: str | None = None) -> agent_billing.Call:
    with db.get_db_immediate() as conn:
        call = budgets._allocate(
            conn, repo.get(conn, mission["id"]), task_id=mission["attempts"][0]["task_id"],
            call_key=uuid4().hex, request_digest="a" * 64, tokens=tokens, micros=micros, timestamp=now or policy.now(),
        )
        ledger.dispatch_reserved(conn, call.id, now or policy.now())
        return call


def _receipt(call: agent_billing.Call, *, tokens: int, micros: int) -> dict:
    value = {
        "id": call.id, "request_digest": "a" * 64, "input_tokens": tokens // 2,
        "output_tokens": tokens - tokens // 2, "cost_microusd": micros,
    }
    with db.get_db_immediate() as conn:
        ledger.save_provider_receipt(conn, call.id, value, policy.now())
    return value


@pytest.mark.parametrize("enabled_at_settlement", [True, False])
def test_late_charge_checks_current_shadow_authority(
    monkeypatch: pytest.MonkeyPatch, enabled_at_settlement: bool,
) -> None:
    """Settle once even if the observation switch changes after dispatch."""
    for name in ("PHASE2", "PHASE3", "PORTFOLIO", "PROPOSALS"):
        monkeypatch.setenv("FORVEN_RESEARCH_" + name, "1")
    monkeypatch.setenv("FORVEN_API_CONTROL_PLANE_ONLY", "1")
    monkeypatch.setenv("FORVEN_RESEARCH_RUNTIME", "0")
    switch = "FORVEN_RESEARCH_PHASE4_SHADOW"
    monkeypatch.setenv(switch, "0" if enabled_at_settlement else "1")
    call = _allocate(start(), tokens=16, micros=0)
    receipt = _receipt(call, tokens=16, micros=0)
    monkeypatch.setenv(switch, "1" if enabled_at_settlement else "0")
    agent_billing.settle_call(call.id, receipt)
    agent_billing.settle_call(call.id, receipt)
    assert scalar("SELECT COUNT(*) FROM agent_model_calls WHERE id=?", call.id) == 1
    assert scalar("SELECT COUNT(*) FROM research_events WHERE action='usage_settled'") == 1
    assert scalar("""
        SELECT COUNT(*) FROM research_outbox o JOIN research_events e ON o.sequence=e.sequence
        WHERE o.source='mission' AND e.action='usage_settled'
    """) == int(enabled_at_settlement)


@pytest.mark.parametrize("window", ["mission_cost", "tokens", "profile_cost"])
def test_concurrent_last_slot_and_idempotent_settlement(window: str) -> None:
    limits = {**draft()["limits"], "max_tokens": 100 if window == "tokens" else 1_000,
              "max_cost_microusd": (10 if window == "mission_cost" else 50) * USD}
    mission = start(limits=limits)
    if window == "profile_cost":
        db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 10})
    settled = _allocate(mission, tokens=70, micros=7 * USD)
    agent_billing.settle_call(settled.id, _receipt(settled, tokens=70, micros=7 * USD))
    _allocate(mission, tokens=20, micros=2 * USD)
    ready = Barrier(2, timeout=10)

    def reserve() -> agent_billing.Call | str:
        ready.wait()
        try:
            return _allocate(mission, tokens=10, micros=USD)
        except Blocked as exc:
            return exc.code

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(reserve) for _ in range(2)]
        results = [f.result() for f in futures]
    winner, = [r for r in results if isinstance(r, agent_billing.Call)]
    expected = {"tokens": "token_limit", "mission_cost": "cost_limit", "profile_cost": "profile_limit"}
    assert expected[window] in results
    receipt = _receipt(winner, tokens=6, micros=600_000)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda _: agent_billing.settle_call(winner.id, receipt), range(2))) == [None, None]
    usage = queries.detail(mission["id"])["usage"]
    assert usage == {
        "tokens": 76, "pending_tokens": 20, "cost_microusd": 7_600_000,
        "pending_microusd": 2_000_000, "experiments": 0,
    }
    assert 10 * USD - usage["cost_microusd"] - usage["pending_microusd"] == 400_000
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 2
    assert scalar("SELECT COUNT(*) FROM agent_call_reservations") == 3
    assert scalar("SELECT SUM(cost_usd) FROM agent_spend_daily") == pytest.approx(7.6)
    assert scalar("SELECT SUM(input_tokens+output_tokens) FROM agent_spend_daily") == 76
    with db.get_db() as conn:
        profile = billing_guard._today(conn)
        assert profile.recorded == pytest.approx(7.6) and profile.reserved == 2 * USD and not profile.unknown


def test_explicit_zero_allows_only_verifiably_free_and_both_counts() -> None:
    mission = start()
    with pytest.raises(Blocked, match="allowance"):
        _allocate(mission, tokens=1, micros=1)
    with pytest.raises(Blocked, match="input and output"):
        _allocate(mission, tokens=17, micros=0)
    for invalid in (None, -1, True, 0.1):
        with pytest.raises(Blocked, match="verified maximum"):
            _allocate(mission, tokens=invalid, micros=0)
    call = _allocate(mission, tokens=16, micros=0)
    agent_billing.settle_call(call.id, _receipt(call, tokens=16, micros=0))
    with db.get_db() as conn:
        usage = billing_guard._today(conn)
        assert usage.free == 1 and not usage.unknown and usage.incoming == usage.outgoing == 8
    with pytest.raises(BillingHold, match="authorized mission"):
        agent_billing.reserve_call(ledger.ROUTE, ledger.MODEL, task_id=0, agent_id="x", token="")


def test_no_rate_no_admission_and_no_implicit_paid_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    mission = create()
    monkeypatch.setattr(cost_pricing, "resolve_rate", lambda *_: None)
    blocked = act(mission, "start")
    assert not blocked["reservations"] and not blocked["attempts"]
    assert blocked["state"] == "blocked" and blocked["experiments"][0]["reason"] == "price_unavailable"


def test_midnight_stop_held_then_late_receipt_uses_original_window(monkeypatch: pytest.MonkeyPatch) -> None:
    mission = start(limits={**draft()["limits"], "max_cost_microusd": USD})
    yesterday = (datetime.fromisoformat(policy.now()) - timedelta(days=1)).replace(hour=23, minute=59)
    call = _allocate(mission, tokens=16, micros=USD, now=yesterday.isoformat())
    with pytest.raises(BillingHold):
        agent_billing.settle_call(call.id, {})
    with pytest.raises(Blocked, match="allowance"):
        _allocate(mission, tokens=0, micros=1)
    cancelled = act(mission, "cancel", reason="Stop despite the outstanding receipt.")
    assert cancelled["usage"]["pending_microusd"] == USD and cancelled["usage"]["pending_tokens"] == 16
    with pytest.raises(MissionError, match="No matching"):
        act(cancelled, "reconcile", reservation_id=call.id, reason="Check again.")
    assert not scalar("SELECT COUNT(*) FROM agent_model_calls")
    cursor = int(queries.events(mission["id"])["next_cursor"])
    receipt = _receipt(call, tokens=9, micros=310_000)
    with db.get_db_immediate() as conn:
        ledger.save_provider_receipt(conn, call.id, receipt, policy.now())
    # Reconnecting operators need a cursor update even if the worker stopped
    # before settlement and the mission version did not change.
    update = queries.events(mission["id"], cursor=cursor)
    assert [e["action"] for e in update["items"]] == ["late_receipt_saved"]
    assert update["version"] == cancelled["version"]
    assert queries.detail(mission["id"])["allowed_actions"] == ["reconcile"]
    monkeypatch.delenv("FORVEN_RESEARCH_MISSIONS")
    after = act(cancelled, "reconcile", reservation_id=call.id, reason="Saved receipt arrived.")
    agent_billing.settle_call(call.id, receipt)
    assert after["state"] == "cancelled" and not after["allowed_actions"]
    assert after["usage"]["pending_microusd"] == 0 and after["usage"]["cost_microusd"] == 310_000
    assert scalar("SELECT day FROM agent_spend_daily") == yesterday.date().isoformat()
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1
    with db.get_db() as conn:
        assert billing_guard._today(conn, yesterday).recorded == pytest.approx(0.31)
        assert billing_guard._today(conn).recorded == 0


def test_disputed_or_excess_usage_halts_and_preserves_actual_spend() -> None:
    mission = start()
    call = _allocate(mission, tokens=16, micros=0)
    receipt = _receipt(call, tokens=17, micros=1)
    with pytest.raises(BillingHold, match="exceeded"):
        agent_billing.settle_call(call.id, receipt)
    disputed = queries.detail(mission["id"])
    assert disputed["reservations"][0]["state"] == "overrun"
    assert disputed["usage"]["tokens"] == 17 and disputed["usage"]["cost_microusd"] == 1
    assert scalar("SELECT SUM(cost_usd) FROM agent_model_calls") == pytest.approx(.000001)
    with db.get_db() as conn, pytest.raises(Blocked):
        ledger.check_receipts(conn, mission["id"])


@pytest.mark.parametrize("changed", [
    {}, {"id": "wrong"}, {"cost_microusd": None}, {"input_tokens": True}, {"total_tokens": 15},
    {"request_digest": "wrong"}, {"output_tokens": -1},
])
def test_different_second_charge_cannot_replace_the_first(changed: dict) -> None:
    mission = start()
    call = _allocate(mission, tokens=16, micros=0)
    receipt = _receipt(call, tokens=16, micros=0)
    agent_billing.settle_call(call.id, receipt)
    with pytest.raises(BillingHold):
        agent_billing.settle_call(call.id, {**receipt, **changed} if changed else {})
    assert queries.detail(mission["id"])["reservations"][0]["state"] == "conflict"
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1
    assert scalar("SELECT SUM(input_tokens+output_tokens) FROM agent_spend_daily") == 16
    with db.get_db_immediate() as conn, pytest.raises(sqlite3.IntegrityError, match="immutable"):
        conn.execute("UPDATE research_reservations SET settled_tokens=0")


def test_rollback_together_before_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    mission = start()
    call = _allocate(mission, tokens=16, micros=0)
    receipt = _receipt(call, tokens=16, micros=0)
    original = agent_billing.write_call_receipt

    def fail_after_insert(*args: object) -> None:
        original(*args)
        raise sqlite3.OperationalError("injected failure")

    with monkeypatch.context() as patch:
        patch.setattr(agent_billing, "write_call_receipt", fail_after_insert)
        with pytest.raises(sqlite3.OperationalError):
            agent_billing.settle_call(call.id, receipt)
    assert not scalar("SELECT COUNT(*) FROM agent_model_calls")
    assert not scalar("SELECT COUNT(*) FROM agent_spend_daily")
    assert queries.detail(mission["id"])["usage"]["pending_tokens"] == 16
    agent_billing.settle_call(call.id, receipt)
    assert queries.detail(mission["id"])["usage"]["tokens"] == 16


def test_disputed_charge_freezes_profile_capacity_and_survives_history_reset() -> None:
    mission = start(limits={**draft()["limits"], "max_cost_microusd": USD})
    db.kv_set("forven:settings", {"agent_daily_cost_cap_usd": 1})
    call = _allocate(mission, tokens=16, micros=USD)
    receipt = _receipt(call, tokens=14, micros=100_000)
    agent_billing.settle_call(call.id, receipt)
    with pytest.raises(BillingHold):
        agent_billing.settle_call(call.id, {**receipt, "cost_microusd": 800_000})
    act(mission, "cancel", reason="Review the disputed receipt.")
    db.factory_reset([key for key in db.FACTORY_RESET_CATEGORIES if key != "agent_task_history"])
    with db.get_db_immediate() as conn, pytest.raises(BillingHold):
        agent_billing.require_call_capacity(conn, datetime.fromisoformat(policy.now()), 1, 900_000)
    assert scalar("SELECT state FROM agent_call_reservations") == "unverified"
    assert queries.detail(mission["id"])["usage"]["pending_microusd"] == 900_000
    assert scalar("SELECT COUNT(*) FROM agent_model_calls") == 1
