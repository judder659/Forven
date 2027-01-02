"""Phase 4 planning with recording routes, disposable profiles, no credentials or sends."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

import pytest
from pydantic import ValidationError

from forven import billing_guard, db
from forven.research_missions import policy, repository as repo, research_policy as rp, research_routes as routes
from forven.research_missions.models import MissionError

_START = datetime(2026, 12, 27, 23, 58, tzinfo=timezone.utc)  # Sunday
_LOCAL = "lmstudio:fixture-local"
_REMOTE = "openai:fixture-remote"
_ROUTING = {"provider_priority": ["lmstudio"], "default_models": {"lmstudio": "fixture-local"},
            "fallback_chains": {"agent:brain": [{"provider": "openai", "model_id": "fixture-remote"}]}}
_SETTINGS = {"agent_model_keys": [_LOCAL, _REMOTE], "agent_daily_cost_cap_usd": 1.0}
_AUTO = {"system_mode": "auto", "paused": False, "generation_paused": False}


def stamp(seconds: int = 0) -> str:
    return (_START + timedelta(seconds=seconds)).isoformat(timespec="microseconds")


def grant(conn: sqlite3.Connection, **changes: object) -> None:
    expires = (datetime.fromisoformat(policy.now()) + timedelta(days=7)).isoformat()
    values = {"expires_at": expires, "scopes": ["research", "synthetic"], "max_experiments": 5,
              "concurrency": 2, "daily_tokens": 1024, "weekly_tokens": 2048, "daily_microusd": 1024,
              "weekly_microusd": 2048, "planning_daily_microusd": 512, "allowed_models": [_LOCAL, _REMOTE],
              "destinations": ["local", "remote"], **changes}
    rp.change(conn, rp.Change(expected_version=rp.status(conn)["version"], mode="autonomous", grant=values))


@pytest.fixture
def clock(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    for key in ("FORVEN_RESEARCH_PHASE4", "FORVEN_RESEARCH_PHASE4_SHADOW", "FORVEN_RESEARCH_PHASE3",
                "FORVEN_RESEARCH_PHASE2", "FORVEN_RESEARCH_MISSIONS", "FORVEN_RESEARCH_PROPOSALS",
                "FORVEN_RESEARCH_PORTFOLIO", "FORVEN_API_CONTROL_PLANE_ONLY"):
        monkeypatch.setenv(key, "1")
    for path in ("socket.socket.connect", "forven.model_selection._provider_has_token"):
        monkeypatch.setattr(path, lambda *a, **k: pytest.fail("Network and credentials are out of scope."))
    now = [0]
    monkeypatch.setattr(policy, "now", lambda: stamp(now[0]))
    db.kv_set("system_state", _AUTO)
    db.kv_set("forven:connected-providers", ["lmstudio", "openai"])
    db.kv_set("forven:settings", _SETTINGS)
    db.kv_set("forven:model-routing", _ROUTING)
    with db.get_db_immediate() as conn:
        rp.install_schema(conn)
        routes.install_schema(conn)
        # A deliberately blank Brain uses global routing. The SQL default
        # provider alone would leave an incomplete operator selection.
        conn.execute("INSERT OR REPLACE INTO agents(id,name,role,enabled,model) VALUES('brain','Planner','brain',1,NULL)")
        grant(conn)
    return now


def plan(**changes: object) -> routes.Plan:
    return routes.Plan.model_validate({"decision_id": repo.new_id(), "version": 1, "mode": "autonomous",
                                      "scope": "research", "source_at": stamp(), "options": ("a"*64, "b"*64),
                                      "max_tokens": 64, "max_microusd": 64, **changes})


def proof(pair: str = _LOCAL, **changes: object) -> routes.RecordingRoute:
    return routes.RecordingRoute.model_validate({
        "pair": pair, "destination": "local" if pair == _LOCAL else "remote", "verified_at": stamp(),
        "access": True, "remaining_tokens": 100, "context": 128, "structured": True, "tools": True,
        "price_version": "recording-v1", **changes,
    })


def reserve(task: routes.Plan, *candidates: routes.RecordingRoute) -> str:
    with db.get_db_immediate() as conn:
        return routes.reserve(conn, task, candidates or (proof(),))


def send(key: str, task: routes.Plan, *candidates: routes.RecordingRoute) -> dict:
    with db.get_db_immediate() as conn:
        routes.dispatch(conn, key, task, candidates or (proof(),))
        return {"id": key, "request_digest": repo.digest(task.model_dump(exclude={"decision_id"})),
                "input_tokens": 11, "output_tokens": 5}


def test_dry_run_does_not_imply_access_or_reveal_provider_content(clock: list[int]) -> None:
    with db.get_db() as conn:
        conn.execute("PRAGMA query_only=ON")
        result = routes.dry_run(conn)
        assert result["status"] == "hold" and result["access"] == "unverified"
        assert result["route_id"] == repo.digest(_LOCAL) and result["fallback_count"] == 1
        assert "fixture-local" not in str(result) and "lmstudio" not in str(result)
        assert routes.usage(conn)["attempts"] == 0
        assert not conn.execute("SELECT 1 FROM agent_call_reservations").fetchone()
        assert not conn.total_changes


@pytest.mark.parametrize("changes", [
    {"price_version": None}, {"access": False}, {"remaining_tokens": None}, {"remaining_tokens": 63},
    {"tools": False}, {"structured": False}, {"context": 60}, {"verified_at": stamp(-301)},
    {"verified_at": stamp(1)}, {"destination": "remote"},
])
def test_no_access_quota_price_or_capability_no_reservation(clock: list[int], changes: dict) -> None:
    with pytest.raises(MissionError):
        reserve(plan(needs_tools=True), proof(**changes))
    with db.get_db() as conn:
        assert routes.usage(conn)["attempts"] == 0


@pytest.mark.parametrize(("key", "value"), [
    ("forven:connected-providers", []), ("forven:settings", {}),
    ("forven:settings", {**_SETTINGS, "agent_daily_cost_cap_usd": 0}),
    ("forven:settings", {**_SETTINGS, "agent_daily_cost_cap_usd": 0.000063}),
    ("forven:provider-paused-until:lmstudio", _START.timestamp() + 600),
    ("forven:provider-health-runtime", {"lmstudio": {"state": "failed"}}),
    ("forven:model-routing", {}), ("system_state", {**_AUTO, "system_mode": "manual"}),
])
def test_recheck_before_send_and_release_only_unsent(clock: list[int], key: str, value: object) -> None:
    task = plan()
    call_id = reserve(task)
    db.kv_set(key, value)
    with pytest.raises(MissionError):
        send(call_id, task)
    with db.get_db_immediate() as conn:
        routes.release(conn, call_id)
        assert routes.usage(conn)["reserved_tokens"] == 0
        assert not conn.execute("SELECT 1 FROM agent_model_calls").fetchone()
        routes.check_ledger(conn)


def test_explicit_rejection_allows_freshly_reserved_fallback_only(clock: list[int]) -> None:
    task = plan(local_only=False, allow_fallback=True)
    candidates = (proof(), proof(_REMOTE))
    first = reserve(task, *candidates)
    send(first, task, *candidates)
    with pytest.raises(MissionError):
        reserve(task, *candidates)
    with db.get_db_immediate() as conn:
        routes.reject(conn, first)
    with pytest.raises(MissionError):
        reserve(task, proof(), proof(_REMOTE, price_version=None))
    second = reserve(task, *candidates)
    assert second != first
    receipt = send(second, task, *candidates)
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, second, receipt) == "settled"
        assert routes.usage(conn) == {"settled_microusd": 16, "settled_tokens": 16, "reserved_tokens": 0,
                                      "reserved_microusd": 0, "attempts": 2, "fallbacks": 1,
                                      "unresolved": 0, "overruns": 0}
        rows = conn.execute("SELECT * FROM research_planning_calls ORDER BY attempt").fetchall()
        assert [(r["state"], r["route_id"]) for r in rows] == [
            ("released", repo.digest(_LOCAL)), ("settled", repo.digest(_REMOTE)),
        ]
        assert billing_guard._today(conn, _START).recorded == .000016
        assert not conn.execute("SELECT 1 FROM agent_tasks").fetchone()
        routes.check_ledger(conn)
    with pytest.raises(MissionError):
        reserve(task, *candidates)


@pytest.mark.parametrize("kwargs", [{"local_only": True}, {"local_only": False, "pinned": _LOCAL},
                                     {"local_only": False, "pinned": _REMOTE}])
def test_no_remote_or_unpinned_substitution(clock: list[int], kwargs: dict) -> None:
    with pytest.raises(MissionError):
        reserve(plan(allow_fallback=True, **kwargs), proof(access=False), proof(_REMOTE))


def test_missing_receipt_survives_restart_utc_week_and_withdrawal(clock: list[int]) -> None:
    task = plan()
    key = reserve(task)
    receipt = send(key, task)
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, None) == "held"
    clock[0] = 180
    with pytest.raises(MissionError, match="outstanding"):
        reserve(plan(source_at=stamp(180)))
    with db.get_db_immediate() as conn:
        assert routes.usage(conn, since=stamp(120))["reserved_microusd"] == 64
        rp.change(conn, rp.Change(expected_version=1, mode="stopped"))
        assert routes.settle(conn, key, receipt) == "settled"
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, receipt) == "settled"
        assert routes.usage(conn, since=stamp(120))["settled_microusd"] == 0
        assert conn.execute("SELECT day,cost_usd FROM agent_spend_daily").fetchall()[0][:] == ("2026-12-27", .000016)
        assert conn.execute("SELECT COUNT(*) FROM agent_model_calls").fetchone()[0] == 1
        routes.check_ledger(conn)


def test_operator_stop_precedes_send_and_late_release(clock: list[int]) -> None:
    task = plan()
    key = reserve(task)
    with db.get_db_immediate() as conn:
        rp.change(conn, rp.Change(expected_version=1, mode="stopped"))
    with pytest.raises(MissionError):
        send(key, task)
    with db.get_db_immediate() as conn:
        routes.release(conn, key)
        assert routes.usage(conn)["reserved_tokens"] == 0


def test_competing_calls_and_replays_charge_once(clock: list[int]) -> None:
    task = plan()

    def run(_: int) -> str | None:
        try:
            return reserve(task)
        except MissionError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        keys = [v for v in pool.map(run, (0, 1)) if v]
    key, = keys
    receipt = send(key, task)
    with pytest.raises(MissionError):
        send(key, task)
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, {**receipt, "input_tokens": True}) == "held"
        assert routes.settle(conn, key, {**receipt, "input_tokens": 80}) == "overrun"
        assert routes.usage(conn)["overruns"] == 1
    clock[0] = 1
    with pytest.raises(MissionError, match="outstanding"):
        reserve(plan(source_at=stamp(1)))


@pytest.mark.parametrize("change", [
    {"daily_tokens": 63}, {"planning_daily_microusd": 0}, {"planning_daily_microusd": 63},
    {"allowed_models": []}, {"destinations": ["remote"]},
])
def test_grant_limit_and_scope(clock: list[int], change: dict) -> None:
    with db.get_db_immediate() as conn:
        grant(conn, **change)
    with pytest.raises(MissionError):
        reserve(plan(version=2))


def test_shared_mission_and_planner_ceiling(clock: list[int]) -> None:
    with db.get_db_immediate() as conn:
        grant(conn, daily_tokens=70)
        rp.reserve(conn, 2, mode="autonomous", scope="synthetic", decision_id=repo.new_id(), source_at=stamp())
    with pytest.raises(MissionError, match="shared research grant"):
        reserve(plan(version=2))


def test_malformed_ledger_blocks_new_attempt(clock: list[int]) -> None:
    task = plan()
    key = reserve(task)
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agent_call_reservations SET max_cost_microusd=0 WHERE id=?", (key,))
    with pytest.raises(MissionError, match="receipts disagree"):
        send(key, task)


def test_idle_deterministic_tasks_have_no_planning_route() -> None:
    with pytest.raises(ValidationError):
        plan(options=("a"*64,))
    with pytest.raises(ValidationError):
        plan(options=("a"*64, "a"*64))


def test_recording_preview_is_query_only_and_model_pin_survives(clock: list[int]) -> None:
    task = plan(allow_fallback=True, local_only=False)
    with db.get_db() as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        candidates = (proof(access=False), proof(_REMOTE))
        view = routes.explain_recording(conn, task, candidates)
        assert view == {"status": "eligible", "reason": "Eligible for this recording only.", "access": "recording",
                        "destination": "remote", "route_id": repo.digest(_REMOTE), "fallback_count": 1,
                        "price_version": "recording-v1", "max_microusd": 64}
        assert routes.explain_recording(conn, plan(pinned=_LOCAL), candidates)["status"] == "hold"
        assert not routes.history(conn)
        assert not conn.total_changes


@pytest.mark.parametrize("replace", [True, False])
def test_deleted_or_reenabled_planner_cannot_inherit_reservation(clock: list[int], replace: bool) -> None:
    task = plan()
    call_id = reserve(task)
    with db.get_db_immediate() as conn:
        old = routes.history(conn)[0]
        if replace:
            conn.execute("INSERT OR REPLACE INTO agents(id,name,role,enabled,model) VALUES('brain','Planner','brain',1,NULL)")
        else:
            conn.execute("UPDATE agents SET enabled=0 WHERE id='brain'")
            conn.execute("UPDATE agents SET enabled=1 WHERE id='brain'")
    with pytest.raises(MissionError, match="changed"):
        send(call_id, task)
    with db.get_db_immediate() as conn:
        routes.release(conn, call_id)
        new = routes.history(conn)[0]
        assert new["state"] == "released" and new["reason"] == "unsent"
        assert old["worker_identity"] == new["worker_identity"]
        assert not conn.execute("SELECT 1 FROM agent_model_calls").fetchone()


def test_same_evidence_reordered_under_different_id_cannot_restart(clock: list[int]) -> None:
    task = plan()
    call_id = reserve(task)
    receipt = send(call_id, task)
    with db.get_db_immediate() as conn:
        routes.settle(conn, call_id, receipt)
    with pytest.raises(MissionError, match="changed"):
        reserve(plan(options=tuple(reversed(task.options)), max_microusd=200))
    with db.get_db() as conn:
        item, = routes.history(conn)
        assert item["price_version"] == "recording-v1"
        assert item["settled_microusd"] == 16
        assert routes.usage(conn)["attempts"] == 1


def test_weekly_total_survives_midnight_but_resets_monday(clock: list[int]) -> None:
    clock[0] = 180  # Monday
    with db.get_db_immediate() as conn:
        grant(conn, daily_tokens=64, weekly_tokens=64)
    task = plan(version=2, source_at=stamp(180))
    call_id = reserve(task)
    receipt = send(call_id, task)
    with db.get_db_immediate() as conn:
        routes.settle(conn, call_id, receipt)
    clock[0] = 86400 + 180
    with db.get_db() as conn:
        assert routes.usage(conn, since=stamp(86400+120))["settled_tokens"] == 0
    with pytest.raises(MissionError, match="shared research"):
        reserve(plan(version=2, source_at=policy.now()), proof(verified_at=policy.now()))
    clock[0] = 7 * 86400 + 180
    with db.get_db_immediate() as conn:
        grant(conn, daily_tokens=64, weekly_tokens=64)
    assert reserve(plan(version=3, source_at=policy.now()), proof(verified_at=policy.now()))


def test_reserved_task_cannot_cross_midnight_before_dispatch(clock: list[int]) -> None:
    task = plan()
    key = reserve(task)
    clock[0] = 180
    with pytest.raises(MissionError, match="stale"):
        send(key, task)
    with db.get_db_immediate() as conn:
        routes.release(conn, key)
        assert routes.usage(conn)["reserved_microusd"] == 0


def test_exact_cap_covers_own_reservation_without_double_counting(clock: list[int]) -> None:
    db.kv_set("forven:settings", {**_SETTINGS, "agent_daily_cost_cap_usd": .000064})
    task = plan()
    key = reserve(task)
    receipt = send(key, task)
    with db.get_db_immediate() as conn:
        routes.settle(conn, key, receipt)
    clock[0] = 5
    with pytest.raises(MissionError, match="ledger"):
        reserve(plan(source_at=policy.now()))


def test_holds_new_research_while_receipt_is_unknown(clock: list[int]) -> None:
    task = plan()
    key = reserve(task)
    send(key, task)
    with db.get_db_immediate() as conn:
        with pytest.raises(MissionError, match="outstanding"):
            rp.reserve(conn, 1, mode="autonomous", scope="synthetic", source_at=stamp(), decision_id=repo.new_id())
        assert routes.history(conn)[0]["state"] == "dispatched"
        assert not conn.execute("SELECT 1 FROM research_grant_usage").fetchone()


def test_expiry_during_planning_prevents_a_send(clock: list[int]) -> None:
    with db.get_db_immediate() as conn:
        grant(conn, expires_at=stamp(5))
    task = plan(version=2)
    key = reserve(task)
    clock[0] = 5
    with pytest.raises(MissionError, match="expired"):
        send(key, task)
    with db.get_db_immediate() as conn:
        routes.release(conn, key)
        assert not conn.execute("SELECT 1 FROM agent_model_calls").fetchone()


def test_altered_evidence_cannot_consume_saved_reservation(clock: list[int]) -> None:
    task = plan()
    key = reserve(task)
    with pytest.raises(MissionError):
        send(key, plan(decision_id=task.decision_id, options=("c"*64, "b"*64)))
    with db.get_db() as conn:
        assert routes.history(conn)[0]["state"] == "reserved"
        assert not conn.execute("SELECT 1 FROM agent_model_calls").fetchone()


def test_profile_conflicting_call_does_not_clear_an_unknown(clock: list[int]) -> None:
    task = plan()
    key = reserve(task)
    send(key, task)
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, {"id": key, "request_digest": "0"*64,
                                         "input_tokens": 11, "output_tokens": 5}) == "held"
        with pytest.raises(MissionError):
            routes.reject(conn, key)
        with pytest.raises(MissionError):
            routes.release(conn, key)
        assert routes.history(conn)[0]["reason"] == "conflicting_usage"
        assert not conn.execute("SELECT 1 FROM agent_model_calls").fetchone()


@pytest.mark.parametrize("malformed", [False, True])
def test_settled_dispute_survives_retries_rollover_and_new_grants(clock: list[int], malformed: bool) -> None:
    task = plan()
    key = reserve(task)
    receipt = send(key, task)
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, receipt) == "settled"
        charge = tuple(conn.execute("SELECT * FROM agent_model_calls").fetchone())
        original = tuple(conn.execute("SELECT * FROM research_planning_calls").fetchone())
    clock[0] = 1
    next_task = plan(source_at=stamp(1))
    pending = reserve(next_task)
    conflict = {**receipt, "output_tokens": False if malformed else 6}
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, conflict) == "held"
    with pytest.raises(MissionError, match="disputed"):
        send(pending, next_task)
    with db.get_db_immediate() as conn:
        routes.release(conn, pending)
        assert routes.settle(conn, key, conflict) == "held"
        assert routes.settle(conn, key, receipt) == "settled"
        assert tuple(conn.execute("SELECT * FROM research_planning_calls WHERE id=?", (key,)).fetchone()) == original
        assert [tuple(row) for row in conn.execute("SELECT * FROM agent_model_calls")] == [charge]
        assert routes.usage(conn)["unresolved"] == 1
        assert routes.usage(conn)["settled_microusd"] == 16
        assert "disputed" in routes.dry_run(conn)["reason"]
        held, = [r for r in routes.history(conn) if r["id"] == key]
        assert (held["state"], held["reason"], held["settled_tokens"]) == ("held", "conflicting_usage", 16)
        with pytest.raises(MissionError, match="disputed"):
            routes.check_ledger(conn)
        for statement in ("DELETE FROM research_planning_disputes",
                          "UPDATE research_planning_disputes SET conflicting_digest=NULL",
                          "INSERT OR REPLACE INTO research_planning_disputes SELECT * FROM research_planning_disputes"):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(statement)
    clock[0] = 180
    with db.get_db_immediate() as conn:
        assert routes.usage(conn, since=stamp(120))["unresolved"] == 1
        assert routes.usage(conn, since=stamp(120))["settled_microusd"] == 0
        grant(conn)
    with pytest.raises(MissionError, match="disputed"):
        reserve(plan(version=2, source_at=policy.now()), proof(verified_at=policy.now()))
    with db.get_db_immediate() as conn:
        with pytest.raises(MissionError, match="disputed"):
            rp.reserve(conn, 2, mode="autonomous", scope="synthetic", source_at=policy.now(), decision_id=repo.new_id())
        assert conn.execute("SELECT COUNT(*) FROM research_planning_disputes").fetchone()[0] == 1
        assert not conn.execute("SELECT 1 FROM research_grant_usage").fetchone()


def test_brain_preference_precedes_the_global_route_everywhere(clock: list[int]) -> None:
    from forven import brain

    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET model='lmstudio',model_id='fixture-local' WHERE id='brain'")
    db.kv_set("forven:model-routing", {
        "provider_priority": ["openai"], "default_models": {"openai": "fixture-remote"},
        "fallback_chains": {},
    })
    assert brain.resolve_brain_provider_model() == tuple(_LOCAL.split(":", 1))
    assert brain.resolve_brain_provider_model("openai", "fixture-remote") == tuple(_REMOTE.split(":", 1))
    task = plan(local_only=False)
    evidence = (proof(), proof(_REMOTE))
    with db.get_db() as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        assert routes.dry_run(conn)["route_id"] == repo.digest(_LOCAL)
        preview = routes.explain_recording(conn, task, evidence)
        assert preview["route_id"] == repo.digest(_LOCAL) and preview["destination"] == "local"
        assert not conn.total_changes
    key = reserve(task, *evidence)
    send(key, task, *evidence)
    with db.get_db() as conn:
        item, = routes.history(conn)
        assert item["route_id"] == repo.digest(_LOCAL)
        assert item["state"] == "dispatched" and item["fallback_count"] == 0


def test_brain_change_between_reservation_and_send_requires_new_review(clock: list[int]) -> None:
    task = plan(local_only=False, allow_fallback=True)
    evidence = (proof(), proof(_REMOTE))
    key = reserve(task, *evidence)
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET model='openai',model_id='fixture-remote' WHERE id='brain'")
    db.kv_set("forven:model-routing", {**_ROUTING, "fallback_chains": {}})
    with pytest.raises(MissionError, match="changed"):
        send(key, task, *evidence)
    with db.get_db_immediate() as conn:
        assert routes.dry_run(conn)["route_id"] == repo.digest(_REMOTE)
        assert routes.history(conn)[0]["state"] == "reserved"
        routes.release(conn, key)


@pytest.mark.parametrize("model", [None, "missing-local"])
def test_missing_brain_selection_cannot_substitute_global_or_fallback(clock: list[int], model: str | None) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET model='lmstudio',model_id=? WHERE id='brain'", (model,))
    db.kv_set("forven:model-routing", {
        **_ROUTING, "provider_priority": ["openai"], "default_models": {"openai": "fixture-remote"},
    })
    with pytest.raises(MissionError):
        reserve(plan(pinned=_LOCAL, allow_fallback=True, local_only=False), proof(), proof(_REMOTE))
    with db.get_db() as conn:
        assert not routes.history(conn)


def test_explicit_brain_fallback_still_requires_permission_for_remote(clock: list[int]) -> None:
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE agents SET model='lmstudio',model_id='fixture-local' WHERE id='brain'")
        grant(conn, destinations=["local"])
    candidates = (proof(access=False), proof(_REMOTE))
    with pytest.raises(MissionError, match="destination"):
        reserve(plan(version=2, allow_fallback=True, local_only=False), *candidates)
    with db.get_db_immediate() as conn:
        grant(conn)
    task = plan(version=3, allow_fallback=True, local_only=False)
    key = reserve(task, *candidates)
    send(key, task, *candidates)
    with db.get_db() as conn:
        item, = routes.history(conn)
        assert item["route_id"] == repo.digest(_REMOTE) and item["fallback_count"] == 1


@pytest.mark.parametrize("fallback_reserved", [False, True])
def test_late_usage_after_rejection_holds_both_ledgers_and_blocks_fallback(
    clock: list[int], fallback_reserved: bool,
) -> None:
    from forven import agent_billing

    task = plan(local_only=False, allow_fallback=True)
    evidence = (proof(), proof(_REMOTE))
    key = reserve(task, *evidence)
    receipt = send(key, task, *evidence)
    with db.get_db_immediate() as conn:
        routes.reject(conn, key)
        assert routes.usage(conn)["unresolved"] == 0
    alternate = reserve(task, *evidence) if fallback_reserved else None
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, receipt) == "held"
        assert routes.settle(conn, key, receipt) == "held"
    if alternate:
        with pytest.raises(MissionError, match="disputed"):
            send(alternate, task, *evidence)
        with db.get_db_immediate() as conn:
            routes.release(conn, alternate)
    with pytest.raises(MissionError, match="disputed"):
        reserve(task, *evidence)
    with db.get_db() as conn:
        assert routes.usage(conn)["unresolved"] == 1
        assert routes.usage(conn)["settled_tokens"] == 0
        assert not conn.execute("SELECT 1 FROM agent_model_calls").fetchone()
        assert tuple(conn.execute("SELECT state,reason FROM research_planning_calls WHERE id=?", (key,)).fetchone()) == (
            "released", "rejected",
        )
        assert conn.execute("SELECT conflicting_digest FROM research_planning_disputes").fetchone()[0] == repo.digest(receipt)
        assert next(item for item in routes.history(conn) if item["id"] == key)["state"] == "held"
        assert conn.execute("SELECT state FROM agent_call_reservations WHERE id=?", (key,)).fetchone()[0] == "unverified"
        with pytest.raises(agent_billing.BillingHold):
            agent_billing.require_call_capacity(conn, _START, 1, 1)
    clock[0] = 180
    with db.get_db_immediate() as conn:
        grant(conn)
        assert billing_guard._today(conn, datetime.fromisoformat(policy.now())).unknown
        with pytest.raises(agent_billing.BillingHold):
            agent_billing.require_call_capacity(conn, datetime.fromisoformat(policy.now()), 1, 1)
    with pytest.raises(MissionError, match="disputed"):
        reserve(plan(version=2, source_at=stamp(180)), proof(verified_at=stamp(180)))


def test_profile_dispute_retains_the_original_charge_and_survives_cap_removal(clock: list[int]) -> None:
    from forven import agent_billing

    task = plan()
    key = reserve(task)
    receipt = send(key, task)
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, receipt) == "settled"
        agent_billing.require_call_capacity(conn, _START, .000100, 84)
    with pytest.raises(agent_billing.BillingHold):
        agent_billing.settle_call(key, {**receipt, "input_tokens": 111})
    with db.get_db() as conn:
        projection = billing_guard._today(conn, _START)
        assert projection.unknown and projection.recorded == .000016 and projection.reserved == 0
        with pytest.raises(agent_billing.BillingHold, match="Unverified"):
            agent_billing.require_call_capacity(conn, _START, .000100, 84)
        assert conn.execute("SELECT count(*) FROM agent_model_calls").fetchone()[0] == 1
    db.kv_set("forven:settings", {**_SETTINGS, "agent_daily_cost_cap_usd": 0})
    with pytest.raises(agent_billing.BillingHold, match="disputed"):
        agent_billing.reserve_call("openai", "gpt-4o-mini", task_id=0, agent_id="brain", token="fake")
    with db.get_db() as conn:
        assert conn.execute("SELECT count(*) FROM agent_call_reservations").fetchone()[0] == 1


@pytest.mark.parametrize("changes", [
    "input_tokens=input_tokens-1,output_tokens=output_tokens+1",
    "cost_usd=cost_usd+0.0000001",
    "estimated_cost_usd=0",
])
def test_planning_and_profile_check_exact_receipts_after_rollover(clock: list[int], changes: str) -> None:
    from forven import agent_billing

    task = plan()
    key = reserve(task)
    receipt = send(key, task)
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, receipt) == "settled"
        conn.execute(f"UPDATE agent_model_calls SET {changes} WHERE id=?", (key,))
    clock[0] = 180
    with db.get_db_immediate() as conn:
        with pytest.raises(MissionError, match="receipts disagree"):
            routes.check_ledger(conn)
        with pytest.raises(MissionError, match="receipts disagree"):
            routes.settle(conn, key, receipt)
        with pytest.raises(agent_billing.BillingHold):
            agent_billing.require_call_capacity(conn, datetime.fromisoformat(policy.now()), 1, 1)
        assert "receipts disagree" in routes.dry_run(conn)["reason"]
    with pytest.raises(MissionError, match="receipts disagree"):
        reserve(plan(source_at=stamp(180)), proof(verified_at=stamp(180)))


def test_old_dispute_still_blocks_profile_after_weekly_reset(clock: list[int]) -> None:
    from forven import agent_billing

    task = plan()
    key = reserve(task)
    receipt = send(key, task)
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, receipt) == "settled"
        # The former planner wrote a dispute without flagging the shared journal.
        conn.execute("INSERT INTO research_planning_disputes VALUES(?,?,?)", (key, stamp(), "a"*64))
    clock[0] = 180
    with db.get_db() as conn:
        conn.execute("PRAGMA query_only=ON")
        assert routes.history(conn)[0]["state"] == "held"
        with pytest.raises(agent_billing.BillingHold):
            agent_billing.require_call_capacity(conn, datetime.fromisoformat(policy.now()), 1, 1)
        assert conn.total_changes == 0
    with pytest.raises(agent_billing.BillingHold):
        agent_billing.settle_call(key, receipt)


def test_rejection_after_charging_cannot_erase_usage_or_clear_a_dispute(clock: list[int]) -> None:
    task = plan()
    key = reserve(task)
    receipt = send(key, task)
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, receipt) == "settled"
        assert routes.reject(conn, key) == "held"
        assert routes.reject(conn, key) == "held"
    with db.get_db() as conn:
        assert routes.usage(conn)["unresolved"] == 1
        assert routes.usage(conn)["settled_tokens"] == 16
        assert billing_guard._today(conn, _START).unknown


def test_matching_usage_without_a_send_marker_needs_reconciliation(clock: list[int]) -> None:
    task = plan()
    key = reserve(task)
    receipt = {"id": key, "request_digest": repo.digest(task.model_dump(exclude={"decision_id"})),
               "input_tokens": 11, "output_tokens": 5}
    with db.get_db_immediate() as conn:
        assert routes.settle(conn, key, receipt) == "held"
    with pytest.raises(MissionError, match="disputed"):
        send(key, task)
    with db.get_db_immediate() as conn:
        with pytest.raises(MissionError):
            routes.release(conn, key)
        assert routes.history(conn)[0]["state"] == "held"
        assert not conn.execute("SELECT 1 FROM agent_model_calls").fetchone()


def test_interrupted_recording_holds_profile_across_midnight_until_matching_usage(clock: list[int]) -> None:
    from forven import agent_billing

    task = plan()
    key = reserve(task)
    receipt = send(key, task)
    clock[0] = 180
    now = datetime.fromisoformat(policy.now())
    with db.get_db_immediate() as conn:
        with pytest.raises(agent_billing.BillingHold):
            agent_billing.require_call_capacity(conn, now, 1, 1)
        assert routes.settle(conn, key, receipt) == "settled"
        agent_billing.require_call_capacity(conn, now, 1, 1)
        assert billing_guard._today(conn, now).recorded == 0
        assert billing_guard._today(conn, _START).recorded == .000016
