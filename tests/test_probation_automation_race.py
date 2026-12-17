"""The watchdog cannot rely on an old snapshot of permission to increase risk."""

from __future__ import annotations

from typing import Any

import pytest

from forven import brain, db, policy, probation
from tests.test_probation import _automation, _in_probation, _strategy, _trade
from tests.test_probation import admission_env as admission_env, env as env


def _paper() -> None:
    _strategy()
    for _ in range(5):
        _trade("S1")


def test_disabling_one_switch_cannot_restore_another_from_a_stale_reader(forven_db: object) -> None:
    _automation(auto_entry=True, auto_graduate=True)
    with db.kv_read_scope() as snapshot:
        snapshot.execute("BEGIN")
        assert probation.get_automation()["auto_entry"]
        probation.set_automation({"auto_entry": False}, actor="api")
        assert probation.get_automation()["auto_entry"]  # original reader still sees the old authorization
        assert not probation.automation_enabled("auto_entry")
        with pytest.raises(probation.ProbationError, match="PROBATION"):
            probation.set_automation({"auto_entry": True}, actor="api")
        saved = probation.set_automation({"auto_graduate": False}, actor="api")
        assert not saved["auto_entry"] and not saved["auto_graduate"]
    assert probation.get_automation() == saved


def test_writer_uses_its_own_transaction_for_consent(forven_db: object) -> None:
    _automation(auto_entry=True, auto_graduate=True)
    with db.get_db_immediate() as conn:
        conn.execute("DELETE FROM kv WHERE key=?", (probation.AUTOMATION_KV_KEY,))
        assert probation.automation_enabled("auto_entry")  # fresh connections see the last commit
        assert not probation.automation_enabled("auto_entry", conn=conn)
        assert not probation.automation_enabled("auto_graduate", conn=conn)


def test_stale_fleet_sweep_leaves_qualified_candidate_for_manual_review(
    env: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _paper()
    _automation(auto_entry=True)
    review = probation._ready_entries

    def review_and_revoke(*args: Any, **kwargs: Any) -> list[dict]:
        ready = review(*args, **kwargs)
        probation.set_automation({"auto_entry": False}, actor="api")
        return ready

    monkeypatch.setattr(probation, "_ready_entries", review_and_revoke)
    out = probation.tick()
    assert out["ready"] == ["S1"] and not out["started"]
    assert not env["transitions"] and probation.get_record("S1") is None
    assert probation.start("S1", actor="api", confirm="PROBATION")["in_probation"]


@pytest.mark.parametrize("saved", [None, {"auto_entry": False}, {"auto_entry": "true"}])
def test_watchdog_cannot_start_without_current_consent(
    env: dict, monkeypatch: pytest.MonkeyPatch, saved: dict | None,
) -> None:
    _paper()
    db.kv_set(probation.AUTOMATION_KV_KEY, saved)
    monkeypatch.setattr(policy, "holdout_gate_reason", lambda *a, **kw: pytest.fail("Started a holdout review"))
    with pytest.raises(probation.ProbationError, match="Automatic probation entry"):
        probation.start("S1", actor=probation.ACTOR)
    assert not env["transitions"]


def test_probation_writer_observes_revocation_after_approved_preflight(
    admission_env: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(brain, "verify_backtest_exists_for_stage_transition", lambda *a: (True, "ok"))
    monkeypatch.setattr("forven.strategies.registry.runtime_unloadable_reason", lambda *a: None)
    _paper()
    _automation(auto_entry=True)
    transition = brain.transition_stage

    def revoke_and_commit(*args: Any, **kwargs: Any) -> dict:
        assert kwargs["probation_entry"]
        probation.set_automation({"auto_entry": False}, actor="api")
        result = transition(*args, **kwargs)
        assert result["reason_code"] == "probation_automation_disabled"
        return result

    monkeypatch.setattr(brain, "transition_stage", revoke_and_commit)
    with pytest.raises(probation.ProbationError, match="Automatic probation entry"):
        probation.start("S1", actor=probation.ACTOR)
    assert probation.get_record("S1") is None
    assert probation._strategy_row("S1")["stage"] == "paper"


def test_manual_size_lock_blocks_a_graduation_already_recommended_by_the_watchdog(
    env: dict, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _in_probation(env, trades=10)
    _automation(auto_graduate=True)
    monkeypatch.setattr(
        policy, "strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "general"}},
    )
    graduate = probation.graduate

    def lock_then_graduate(sid: str, **kwargs: Any) -> dict:
        probation.set_size(sid, 25, actor="api")
        return graduate(sid, **kwargs)

    monkeypatch.setattr(probation, "graduate", lock_then_graduate)
    assert not probation.check_live_records()["graduated"]
    record = probation.get_record("S1")
    assert record["size_locked"] and record["size_pct"] == 25 and record["state"] == "active"


@pytest.mark.parametrize(("trades", "switch", "size"), [(5, "auto_entry", 50), (10, "auto_graduate", 100)])
@pytest.mark.parametrize("moment", ["live_review", "commit"])
def test_revocation_during_live_review_or_before_commit_preserves_current_size(
    env: dict, monkeypatch: pytest.MonkeyPatch, trades: int, switch: str, size: int, moment: str,
) -> None:
    _in_probation(env, trades=trades)
    monkeypatch.setattr(
        policy, "strategy_breadth", lambda sid: {"status": "done", "summary": {"verdict": "general"}},
    )
    _automation(**{switch: True})
    original = probation._save
    attempts = []

    def interleave(sid: str, **fields: Any) -> str:
        if "size_pct" in fields:
            attempts.append(fields["size_pct"])
        if ((moment == "live_review" and "last_check" in fields)
                or (moment == "commit" and "size_pct" in fields)):
            probation.set_automation({switch: False}, actor="api")
        return original(sid, **fields)

    monkeypatch.setattr(probation, "_save", interleave)
    out = probation.check_live_records()
    assert not probation.get_automation()[switch]
    assert attempts == ([size] if moment == "commit" else [])
    assert not out["stepped"] and not out["graduated"]
    record = probation.get_record("S1")
    assert record["size_pct"] == 25 and record["state"] == "active"
    assert not any(event["event"] in {"size_step", "graduated"} for event in record["history"])
    monkeypatch.setattr(probation, "_save", original)
    probation.set_size("S1", size, actor="api", confirm="GO LIVE")
    assert probation.get_record("S1")["size_pct"] == size
