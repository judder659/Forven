"""Administrative recovery and explicit denials for legacy promotion overrides."""

import json

import pytest

import forven.brain as brain
from forven.db import get_db
from forven.exchange.risk import get_live_notional_ceilings
import forven.strategy_lifecycle as sl
from forven.strategy_lifecycle import (
    LifecycleTransitionBody,
    StrategyPromoteBody,
    promote_strategy,
    transition_lifecycle_strategy,
)


def _seed(forven_db, sid="S-OVR", stage="paper", source="manual"):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, name, type, status, stage, owner, display_id, symbol, created_at) "
            "VALUES (?, ?, 'rsi_momentum', ?, ?, 'brain', ?, 'BTC/USDT', ?)",
            (sid, sid, stage, stage, sid, sl._now()),
        )
        conn.commit()
    return sid


def _capture_transition(monkeypatch):
    captured = {}

    def _fake(**kw):
        captured.update(kw)
        return {"from": "paper", "to": kw["target_stage"], "blocked_reason": None}

    monkeypatch.setattr("forven.brain.transition_stage", _fake)
    return captured


# --- promote_strategy -------------------------------------------------------

def test_force_is_neutered_for_live_without_override(forven_db, monkeypatch):
    sid = _seed(forven_db)
    cap = _capture_transition(monkeypatch)
    promote_strategy(sid, StrategyPromoteBody(to_status="live_graduated", from_status="paper", force=True))
    assert cap["force"] is False  # force stripped for the capital stage
    assert cap["actor"] == "api"


@pytest.mark.parametrize("target", ["live_graduated", "live", "deployed", "execution", "promoted"])
@pytest.mark.parametrize("route", ["promote", "lifecycle"])
def test_direct_live_override_cannot_change_stage_or_store_a_cap(forven_db, target, route):
    sid = _seed(forven_db)
    options = {"override": True, "confirm": "GO LIVE", "live_notional_ceiling_usd": 1000}
    if route == "promote":
        result = promote_strategy(sid, StrategyPromoteBody(to_status=target, from_status="paper", **options))
        assert result["to_status"] == "paper"
    else:
        result = transition_lifecycle_strategy(LifecycleTransitionBody(
            strategy_id=sid, to_state=target, actor="system", **options,
        ))
        assert result["to_state"] == "paper"
    assert not result["ok"] and result["reason_code"] == "probation_required"
    assert sid not in get_live_notional_ceilings()
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "paper"
        assert not conn.execute("SELECT 1 FROM strategy_probation WHERE strategy_id=?", (sid,)).fetchone()
        event = conn.execute("SELECT * FROM strategy_events WHERE strategy_id=?", (sid,)).fetchone()
    assert event["from_state"] == event["to_state"] == "paper"
    assert event["actor"] == ("api" if route == "promote" else "system")
    assert json.loads(event["details_json"])["motion"] == "probation_required"


def test_quick_screen_cannot_be_forced_into_gauntlet(forven_db, monkeypatch):
    sid = _seed(forven_db, stage="quick_screen")
    with monkeypatch.context() as patch:
        cap = _capture_transition(patch)
        promote_strategy(sid, StrategyPromoteBody(to_status="gauntlet", from_status="quick_screen", force=True))
        assert cap["force"] is False
    denied = brain.transition_stage(sid, "testing", actor="api", force=True)
    assert denied["to"] == "quick_screen" and denied["reason_code"] == "promotion_override_denied"


def test_manual_live_to_paper_demotion_executes(forven_db, monkeypatch):
    """An operator DEMOTION into paper keeps force: the click IS the dethrone
    approval, so it must not bounce into a self-approval loop."""
    sid = _seed(forven_db, stage="live_graduated")
    cap = _capture_transition(monkeypatch)
    promote_strategy(sid, StrategyPromoteBody(to_status="paper", force=True))
    assert cap["force"] is True
    assert cap["target_stage"] == "paper"


def test_manual_promotion_into_paper_still_neutered(forven_db, monkeypatch):
    """Moving UP into paper (gauntlet -> paper) keeps the neutered force."""
    sid = _seed(forven_db, stage="gauntlet")
    cap = _capture_transition(monkeypatch)
    promote_strategy(sid, StrategyPromoteBody(to_status="paper", force=True))
    assert cap["force"] is False


def test_lifecycle_live_to_paper_demotion_executes(forven_db, monkeypatch):
    sid = _seed(forven_db, stage="live_graduated")
    cap = _capture_transition(monkeypatch)
    transition_lifecycle_strategy(
        LifecycleTransitionBody(strategy_id=sid, to_state="paper", actor="manual", force=True)
    )
    assert cap["force"] is True
    assert cap["target_stage"] == "paper"


# --- transition_lifecycle_strategy -----------------------------------------

def test_lifecycle_override_cannot_change_an_actor_or_bypass_paper(forven_db):
    sid = _seed(forven_db, stage="gauntlet")
    result = transition_lifecycle_strategy(
        LifecycleTransitionBody(strategy_id=sid, to_state="paper_running", actor="system", override=True)
    )
    assert not result["ok"] and result["to_state"] == "backtesting"
    assert result["actor"] == "system"
    assert result["reason_code"] == "promotion_override_denied"
    with get_db() as conn:
        event = conn.execute("SELECT * FROM strategy_events WHERE strategy_id=?", (sid,)).fetchone()
    assert event["actor"] == "system"
    assert event["from_state"] == event["to_state"] == "gauntlet"


def test_lifecycle_no_override_neuters_force(forven_db, monkeypatch):
    sid = _seed(forven_db)
    cap = _capture_transition(monkeypatch)
    transition_lifecycle_strategy(
        LifecycleTransitionBody(strategy_id=sid, to_state="live", actor="manual", force=True)
    )
    assert cap["force"] is False
    assert cap["actor"] == "manual"  # preserved when no override


@pytest.mark.parametrize("target", ["review", "ceoreview", "ceo-review", "ceo_review", "typo"])
def test_legacy_read_aliases_cannot_reset_a_strategy_on_writes(forven_db, target):
    sid = _seed(forven_db, stage="gauntlet")
    result = promote_strategy(sid, StrategyPromoteBody(to_status=target))
    assert not result["ok"] and result["reason_code"] == "invalid_stage"
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "gauntlet"


@pytest.mark.parametrize("route", ["promote", "lifecycle", "batch"])
def test_queued_approval_is_never_a_success(forven_db, monkeypatch, route):
    from forven.routers.strategies import BatchTransitionBody, batch_transition_strategies

    sid = _seed(forven_db, stage="gauntlet")
    monkeypatch.setattr(brain, "transition_stage", lambda **kw: {
        "to": "paper", "from": "gauntlet", "approval_id": "21",
        "reason_code": "operator_promotion_approval_required",
    })
    if route == "batch":
        response = batch_transition_strategies(BatchTransitionBody(ids=[sid], stage="paper"))
        assert not response["ok"] and not response["transitioned"]
        result = response["failed"][0]
    elif route == "promote":
        result = promote_strategy(sid, StrategyPromoteBody(to_status="paper"))
        assert not result["ok"] and result["to_status"] == "gauntlet"
    else:
        result = transition_lifecycle_strategy(LifecycleTransitionBody(strategy_id=sid, to_state="paper"))
        assert not result["ok"] and result["to_state"] == "backtesting"
    assert result["approval_id"] == "21" and result["reason_code"] == "operator_promotion_approval_required"


@pytest.mark.parametrize("route", ["promote", "lifecycle"])
def test_operator_can_reduce_risk_without_requesting_an_override(forven_db, route):
    sid = _seed(forven_db, stage="live_graduated")
    if route == "promote":
        result = promote_strategy(sid, StrategyPromoteBody(from_status="live_graduated", to_status="paper"))
    else:
        result = transition_lifecycle_strategy(LifecycleTransitionBody(strategy_id=sid, to_state="paper", actor="ui"))
    assert result["ok"], result
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "paper"
        assert not conn.execute("SELECT 1 FROM approvals WHERE target_id=?", (sid,)).fetchone()


def test_direct_probation_writer_rejects_waived_evidence(forven_db, probation_context):
    sid = _seed(forven_db)
    proof = {**probation_context(sid), "bypassed": ["deflated_sharpe"]}
    result = brain.transition_stage(sid, "live", actor="api", probation_entry=True, probation_context=proof)
    assert result["to"] == "paper" and result["reason_code"] == "stale_validation"
