"""Profile-local receipts, concurrent operator decisions, transitions and upgrades."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest
from pydantic import ValidationError

from forven import db, migrations
from forven.research_missions import commands, policy, queries, receipts, worker
from forven.research_missions.models import Command, CreateMission, MissionError
from tests.mission_helpers import act, create, decision, draft, enable, scalar, start


@pytest.fixture(autouse=True)
def profile(forven_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    enable(monkeypatch)


def test_replay_scope_and_visibility_precede_freshness(monkeypatch: pytest.MonkeyPatch) -> None:
    request = CreateMission.model_validate(draft())
    created = commands.create(request)
    run = decision(created, "start")
    active = commands.execute(created["id"], run)
    stopped = act(active, "cancel", reason="Stop this comparison.")
    assert not worker.has_work()
    monkeypatch.setenv("FORVEN_RESEARCH_MISSIONS", "0")
    monkeypatch.setattr(policy, "now", lambda: "2099-01-01T00:00:00.000000+00:00")
    assert commands.create(request) == created
    assert commands.execute(created["id"], run) == active
    with pytest.raises(MissionError) as changed:
        commands.create(request.model_copy(update={"source": "local"}))
    assert changed.value.status == 409 and changed.value.current == stopped
    with pytest.raises(MissionError) as changed:
        commands.execute(created["id"], run.model_copy(update={"reason": "Changed"}))
    assert changed.value.current["state"] == "cancelled"
    assert scalar("SELECT COUNT(*) FROM research_commands") == 3
    assert scalar("SELECT COUNT(*) FROM research_events") == 3
    with db.get_db_immediate() as conn:
        conn.execute("UPDATE research_missions SET owner='other'")
    with pytest.raises(MissionError) as hidden:
        commands.create(request)
    assert hidden.value.status == 404 and hidden.value.current is None
    assert not queries.list_missions()["items"]


def test_two_starts_one_owner_and_explicit_stale_conflict() -> None:
    mission = create()
    cmd = decision(mission, "start")
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda c: commands.execute(mission["id"], c), [cmd, cmd]))
    assert results[0] == results[1]
    assert len(results[0]["attempts"]) == 1
    assert scalar("SELECT COUNT(*) FROM agent_tasks") == 1
    with pytest.raises(MissionError) as conflict:
        act(mission, "start")
    assert conflict.value.status == 409 and conflict.value.current == results[0]
    with pytest.raises(MissionError):
        act(results[0], "start")


def test_crash_before_receipt_rolls_back_task_and_version(monkeypatch: pytest.MonkeyPatch) -> None:
    mission = create()
    cmd = decision(mission, "start")

    def crash(*args: object) -> dict:
        raise RuntimeError("before commit")

    with monkeypatch.context() as patch:
        patch.setattr(receipts, "record", crash)
        with pytest.raises(RuntimeError, match="before commit"):
            commands.execute(mission["id"], cmd)
    assert queries.detail(mission["id"]) == mission
    for table in ("agent_tasks", "research_attempts", "research_experiments", "research_reservations"):
        assert scalar(f"SELECT COUNT(*) FROM {table}") == 0
    assert commands.execute(mission["id"], cmd)["state"] == "active"


@pytest.mark.parametrize("mode", ["paper_off", "disabled", "mainnet", "propr_live"])
def test_feature_off_denies_new_dispatch_and_preserves_history(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    mission = start()
    waiting = create()
    if mode == "paper_off":
        monkeypatch.setattr("forven.config.get_execution_mode", lambda: "live")
    elif mode == "disabled":
        monkeypatch.delenv("FORVEN_RESEARCH_MISSIONS")
    else:
        monkeypatch.setenv(f"FORVEN_ALLOW_{mode.upper()}", "1")
    page = queries.list_missions()
    assert not page["enabled"] and len(page["items"]) == 2 and page["disabled_reason"]
    with pytest.raises(MissionError) as exc:
        act(waiting, "start")
    assert exc.value.status == 503
    with pytest.raises(MissionError):
        create()
    assert worker.process_one()
    blocked = queries.detail(mission["id"])
    assert blocked["state"] == "blocked" and blocked["attempts"][0]["failure_class"] == "disabled"
    assert not blocked["reservations"]
    assert act(blocked, "cancel", reason="Stop.")["state"] == "cancelled"


def test_draft_has_no_claim_authority_and_amendments_preserve_lineage() -> None:
    draft_record = create()
    edited = act(draft_record, "edit", objective="Test the filter over the later sample.")
    assert edited["version"] == 2 and not edited["attempts"] and not worker.has_work()
    queued = act(edited, "start")
    original = queued["experiments"][0]
    with pytest.raises(MissionError, match="Pause"):
        act(queued, "amend", source="local", reason="Switch data.")
    paused = act(queued, "pause")
    assert not worker.has_work() and paused["pending_stops"] == 0
    resumed = act(paused, "resume")
    assert resumed["attempts"] == queued["attempts"]
    assert resumed["experiments"] == queued["experiments"]
    amended = act(act(resumed, "pause"), "amend", source="local", reason="Use the local data.")
    previous, next_experiment = amended["experiments"]
    assert previous["state"] == "closed" and previous["conclusion"] == "untested"
    assert next_experiment["revision"] == 2 and next_experiment["parent_id"] == original["id"]
    assert next_experiment["hypothesis_id"] != original["hypothesis_id"]
    assert queries.experiment(original["id"])["scope"]["source"] == "synthetic"
    assert amended["attempts"][0]["status"] == "cancelled"
    assert len(act(amended, "resume")["attempts"]) == 2


def test_low_limit_blocks_with_no_spend_or_dispatch_then_explicit_amend() -> None:
    limits = {**draft()["limits"], "max_tokens": 15}
    blocked = act(create(limits=limits), "start")
    assert blocked["state"] == "blocked" and not blocked["attempts"] and not worker.has_work()
    assert blocked["experiments"][0]["reason"] == "token_limit"
    enlarged = act(blocked, "amend", reason="Cover the known maximum.", limits={**limits, "max_tokens": 16})
    assert enlarged["state"] == "paused" and not worker.has_work()
    active = act(enlarged, "resume")
    reduced = act(active, "amend", reason="Use a smaller limit.", limits=limits)
    assert reduced["state"] == "blocked" and not worker.has_work()
    assert not reduced["reservations"]
    partial = act(reduced, "close", reason="Do not extend the allowance.")
    assert partial["state"] == "completed" and "Untested" in partial["summary"]
    assert partial["attempts"][0]["status"] == "cancelled"
    with pytest.raises(MissionError):
        act(partial, "resume")


def test_paused_deadline_is_absolute_and_get_does_not_expire(monkeypatch: pytest.MonkeyPatch) -> None:
    paused = act(start(), "pause")
    deadline = paused["limits"]["deadline"]
    monkeypatch.setattr(policy, "now", lambda: deadline)
    due = queries.detail(paused["id"])
    assert due["state"] == "paused" and due["deadline_elapsed"] and not due["allowed_actions"]
    assert worker.has_work()
    with pytest.raises(MissionError) as expired:
        act(paused, "amend", limits=draft()["limits"], reason="Too late.")
    assert expired.value.current["state"] == "expired"
    assert queries.detail(paused["id"])["state"] == "expired"
    assert not worker.has_work()


@pytest.mark.parametrize("missing", ["max_tokens", "max_cost_microusd", "max_experiments", "deadline"])
def test_limits_explicit_and_strict(missing: str) -> None:
    payload = draft()
    del payload["limits"][missing]
    with pytest.raises(ValidationError):
        CreateMission.model_validate(payload)


@pytest.mark.parametrize("invalid", [
    {"market": "other"}, {"source": "remote"}, {"strategy_id": "S00001"},
    {"objective": "  "}, {"force": True}, {"provider": "cli"}, {"owner": "other"},
])
def test_closed_scope(invalid: dict) -> None:
    with pytest.raises(ValidationError):
        CreateMission.model_validate(draft(**invalid))


def test_offsets_deadlines_and_shape() -> None:
    data = draft()
    for bad in ({"max_tokens": True}, {"max_tokens": 1.5}, {"max_cost_microusd": -1},
                {"deadline": "2030-01-01T12:00:00"}, {"max_experiments": 0}):
        with pytest.raises(ValidationError):
            CreateMission.model_validate({**data, "limits": {**data["limits"], **bad}})
    for days in (-1, 31):
        deadline = (datetime.fromisoformat(policy.now()) + timedelta(days=days)).isoformat()
        with pytest.raises(MissionError) as wrong:
            create(limits={**data["limits"], "deadline": deadline})
        assert wrong.value.status == 422
    for bad in ({"action": "start", "source": "local"}, {"action": "cancel"}, {"action": "handoff"},
                {"action": "reconcile", "reason": "No receipt."}, {"action": "amend", "reason": "Missing limits."}):
        with pytest.raises(ValidationError):
            Command.model_validate({"command_id": uuid4().hex, "expected_version": 1, **bad})


def test_fresh_upgrade_reopen_and_append_only_history() -> None:
    migration = "2026_12_directed_research_missions"
    tables = ("research_handoffs", "research_events", "research_commands", "research_evidence",
              "research_reservations", "research_attempts", "research_experiments", "research_missions")
    with db.get_db_immediate() as conn:
        fresh = {table: conn.execute(f"PRAGMA table_info({table})").fetchall() for table in tables}
        assert migrations.is_applied(conn, migration) and all(fresh.values())
        conn.execute("INSERT INTO kv(key, value) VALUES('existing:operator', 'true')")
        for table in tables:
            conn.execute(f"DROP TABLE {table}")
        conn.execute("DELETE FROM schema_migrations WHERE name=?", (migration,))
    with db.get_db() as conn:
        assert migrations.apply_pending(conn) == [migration]
        assert {table: conn.execute(f"PRAGMA table_info({table})").fetchall() for table in tables} == fresh
        assert migrations.apply_pending(conn) == []
    saved = start()
    db.init_db()
    assert queries.detail(saved["id"]) == saved
    assert scalar("SELECT value FROM kv WHERE key='existing:operator'") == "true"
    for table in ("research_commands", "research_events"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"), db.get_db_immediate() as conn:
            conn.execute(f"DELETE FROM {table}")
    with db.get_db() as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_international_amendment_reason_is_bounded_by_characters() -> None:
    mission = start()
    reason = "👍" * 500
    blocked = act(mission, "amend", reason=reason, limits={**mission["limits"], "max_tokens": 0})
    assert blocked["state"] == "blocked"
    assert reason in scalar("SELECT payload_json FROM research_events WHERE action='amend'")


def test_restart_keeps_legacy_bucket_and_existing_hypothesis_numbers() -> None:
    from forven.hypotheses import create_hypothesis

    valid = create_hypothesis(
        title="Volume", market_thesis="Test volume", mechanism="Compare the last filter",
        target_assets=["BTC/USDT"], target_timeframes=["4h"], source_type="operator",
    )
    assert valid["display_id"] == "H00001"
    with db.get_db_immediate() as conn:
        conn.execute(
            """INSERT INTO hypotheses(id,title,market_thesis,mechanism,target_assets,target_timeframes,
                   lane,source_type,created_at)
               VALUES('unnumbered','Older','Older','No display ID','[]','[]','research','test','2001-01-01')""",
        )
    for _ in range(2):
        db.init_db()
        assert scalar("SELECT display_id FROM hypotheses WHERE id='HYP-LEGACY'") == "H000"
        assert scalar("SELECT display_id FROM hypotheses WHERE id=?", valid["id"]) == valid["display_id"]
        assert scalar("SELECT display_id FROM hypotheses WHERE id='unnumbered'") == "H00002"
        assert scalar("SELECT next_val FROM container_counters WHERE prefix='H'") == 3
