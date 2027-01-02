"""Paper→live graduation recommender (LIVE-LOOP-1, 2026-07-07).

The recommender only ever QUEUES an operator approval — nothing here arms
capital. The contract under test: fail-closed eligibility (soak, forward PnL,
strict checklist, MEASURED-cost gate), ships-dark default, pending dedupe,
deny cooldown, and the bounded daily queue.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from forven.db import get_db, kv_set
from forven.live_graduation import (
    GRADUATION_APPROVAL_TYPE,
    check_measured_cost_gate,
    evaluate_graduation_candidate,
    measured_execution_skew,
    queue_graduation_recommendations,
    run_live_graduation_scan,
)


def _iso_days_ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


def _insert_paper_strategy(sid: str, *, soak_days: float = 30.0):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategies (id, display_id, name, type, status, stage, owner, "
            "symbol, timeframe, stage_changed_at) "
            "VALUES (?, ?, ?, 'squeeze_flow_thrust_x', 'paper', 'paper', 'brain', 'BTC', '1h', ?)",
            (sid, sid, sid, _iso_days_ago(soak_days)),
        )


def _insert_closed_paper_trades(sid: str, n: int, *, pnl: float = 1.0,
                                entry_skew: float | None = 1.0, exit_skew: float | None = 1.0):
    with get_db() as conn:
        for i in range(n):
            conn.execute(
                "INSERT INTO trades (id, strategy, strategy_id, asset, direction, status, "
                "execution_type, pnl, entry_slippage_bps, exit_slippage_bps, opened_at, closed_at) "
                "VALUES (?, ?, ?, 'BTC', 'long', 'CLOSED', 'paper', ?, ?, ?, ?, ?)",
                (f"{sid}-t{i}", sid, sid, pnl, entry_skew, exit_skew,
                 _iso_days_ago(5), _iso_days_ago(2)),
            )


def _patch_checklist(monkeypatch, ready: bool = True):
    import forven.policy as policy

    steps = [] if ready else [{"name": "optimization", "status": "failed", "detail": "no run"}]
    monkeypatch.setattr(
        policy, "check_paper_live_readiness",
        lambda sid: {"ready": ready, "steps": steps, "strategy_id": sid},
    )
    _patch_probation(monkeypatch, eligible=True)


def _patch_probation(monkeypatch, eligible: bool = True):
    import forven.probation as probation

    failing = [] if eligible else [
        {"key": "edge_covers_costs", "label": "Edge covers costs", "ok": False, "detail": "1.8x (need 2x)"},
    ]
    monkeypatch.setattr(
        probation, "entry_check",
        lambda sid, *a, **kw: {"eligible": eligible, "failing": failing, "checks": failing},
    )


def _pending_recommendations(sid: str | None = None) -> list:
    query = "SELECT * FROM approvals WHERE approval_type = ? AND status = 'pending_approval'"
    params: tuple = (GRADUATION_APPROVAL_TYPE,)
    if sid is not None:
        query += " AND target_id = ?"
        params = (*params, sid)
    with get_db() as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


# ── measured-cost gate ───────────────────────────────────────────────────────


def test_cost_gate_fails_closed_on_thin_measurement(forven_db):
    _insert_paper_strategy("s-thin")
    _insert_closed_paper_trades("s-thin", 2)  # below graduation_min_measured_trades=5
    ok, detail, stats = check_measured_cost_gate("s-thin")
    assert not ok
    assert "insufficient measured fills" in detail
    assert stats["trades"] == 2


def test_cost_gate_rejects_over_budget_skew(forven_db):
    # default budget = 2*(4.5+2.0) = 13 bps round-trip; 40 bps blows it
    _insert_paper_strategy("s-slippy")
    _insert_closed_paper_trades("s-slippy", 8, entry_skew=20.0, exit_skew=20.0)
    ok, detail, stats = check_measured_cost_gate("s-slippy")
    assert not ok
    assert "exceeds the modeled cost budget" in detail
    assert stats["over_budget"] is True


def test_cost_gate_passes_within_budget(forven_db):
    _insert_paper_strategy("s-clean")
    _insert_closed_paper_trades("s-clean", 8, entry_skew=1.0, exit_skew=1.0)
    ok, _, stats = check_measured_cost_gate("s-clean")
    assert ok
    assert stats["mean_round_trip_skew_bps"] == 2.0
    assert stats["budget_round_trip_bps"] == 13.0


def test_skew_scoped_to_strategy_and_paper_bucket(forven_db):
    _insert_paper_strategy("s-a")
    _insert_paper_strategy("s-b")
    _insert_closed_paper_trades("s-a", 5, entry_skew=1.0, exit_skew=1.0)
    _insert_closed_paper_trades("s-b", 5, entry_skew=50.0, exit_skew=50.0)
    stats = measured_execution_skew("s-a")
    assert stats["trades"] == 5
    assert stats["mean_round_trip_skew_bps"] == 2.0  # s-b's skew never bleeds in


# ── eligibility ladder ───────────────────────────────────────────────────────


def _strategy_row(sid: str) -> dict:
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, display_id, name, type, symbol, timeframe, stage_changed_at "
            "FROM strategies WHERE id = ?", (sid,),
        ).fetchone()
    return dict(row)


def test_short_soak_blocks(forven_db, monkeypatch):
    _patch_checklist(monkeypatch, ready=True)
    _insert_paper_strategy("s-young", soak_days=3.0)
    _insert_closed_paper_trades("s-young", 12)
    verdict = evaluate_graduation_candidate(_strategy_row("s-young"))
    assert not verdict["eligible"]
    assert any("soak" in r for r in verdict["reasons"])


def test_negative_forward_pnl_blocks(forven_db, monkeypatch):
    _patch_checklist(monkeypatch, ready=True)
    _insert_paper_strategy("s-loser")
    _insert_closed_paper_trades("s-loser", 12, pnl=-1.0)
    verdict = evaluate_graduation_candidate(_strategy_row("s-loser"))
    assert not verdict["eligible"]
    assert any("PnL" in r for r in verdict["reasons"])


def test_strict_checklist_failure_blocks(forven_db, monkeypatch):
    _patch_checklist(monkeypatch, ready=False)
    _insert_paper_strategy("s-unready")
    _insert_closed_paper_trades("s-unready", 12)
    verdict = evaluate_graduation_candidate(_strategy_row("s-unready"))
    assert not verdict["eligible"]
    assert any("checklist" in r for r in verdict["reasons"])
    assert "optimization" in verdict["evidence"]["strict_checklist_failed"]


def test_fully_eligible_candidate_and_arm_sizing(forven_db, monkeypatch):
    _patch_checklist(monkeypatch, ready=True)
    _insert_paper_strategy("s-grad")
    _insert_closed_paper_trades("s-grad", 12)
    verdict = evaluate_graduation_candidate(_strategy_row("s-grad"))
    assert verdict["eligible"], verdict["reasons"]
    assert verdict["proposed_arm_usd"] == 100.0  # graduation_base_arm_usd

    from forven.db import kv_get, kv_set

    settings = kv_get("forven:settings", {}) or {}
    kv_set("forven:settings", {**settings, "graduation_base_arm_usd": 900})
    capped = evaluate_graduation_candidate(_strategy_row("s-grad"))
    assert capped["proposed_arm_usd"] == 250.0  # graduation_max_arm_usd cap


# ── recommendation queue ─────────────────────────────────────────────────────


def test_queue_creates_approval_and_dedupes(forven_db, monkeypatch):
    _patch_checklist(monkeypatch, ready=True)
    _insert_paper_strategy("s-grad")
    _insert_closed_paper_trades("s-grad", 12)

    first = queue_graduation_recommendations()
    assert [q["strategy_id"] for q in first["queued"]] == ["s-grad"]
    pending = _pending_recommendations("s-grad")
    assert len(pending) == 1
    assert pending[0]["requested_status"] == "live_graduated"
    assert "Approval records your agreement only" in pending[0]["reason"]
    assert "Start probation" in pending[0]["reason"]
    assert "GO-LIVE" not in pending[0]["reason"]
    assert json.loads(pending[0]["payload"])["executes_nothing"] is True

    second = queue_graduation_recommendations()
    assert second["queued"] == []
    assert any(s["reason"] == "pending recommendation exists" for s in second["skipped"])
    assert len(_pending_recommendations("s-grad")) == 1


def test_deny_cooldown_blocks_requeue(forven_db, monkeypatch):
    _patch_checklist(monkeypatch, ready=True)
    _insert_paper_strategy("s-grad")
    _insert_closed_paper_trades("s-grad", 12)

    queue_graduation_recommendations()
    with get_db() as conn:
        conn.execute(
            "UPDATE approvals SET status = 'denied', updated_at = ? "
            "WHERE approval_type = ? AND target_id = 's-grad'",
            (datetime.now(timezone.utc).isoformat(), GRADUATION_APPROVAL_TYPE),
        )

    blocked = queue_graduation_recommendations()
    assert blocked["queued"] == []
    assert any(s["reason"] == "deny cooldown" for s in blocked["skipped"])


def test_daily_limit_bounds_queue(forven_db, monkeypatch):
    _patch_checklist(monkeypatch, ready=True)
    for i in range(4):
        sid = f"s-grad-{i}"
        _insert_paper_strategy(sid)
        _insert_closed_paper_trades(sid, 12)

    result = queue_graduation_recommendations()
    assert len(result["queued"]) == 2  # graduation_daily_limit default
    assert sum(1 for s in result["skipped"] if s["reason"] == "daily limit") == 2


# ── ships dark ───────────────────────────────────────────────────────────────


def test_scheduler_entry_ships_dark(forven_db, monkeypatch):
    _patch_checklist(monkeypatch, ready=True)
    _insert_paper_strategy("s-grad")
    _insert_closed_paper_trades("s-grad", 12)

    assert run_live_graduation_scan() is None  # default: recommender disabled
    assert _pending_recommendations() == []

    kv_set("forven:settings", {"live_graduation_recommender_enabled": True})
    result = run_live_graduation_scan()
    assert result is not None
    assert [q["strategy_id"] for q in result["queued"]] == ["s-grad"]


# ── one path to live: probation entry checks ─────────────────────────────────


def test_probation_entry_failure_blocks(forven_db, monkeypatch):
    _patch_checklist(monkeypatch, ready=True)
    _patch_probation(monkeypatch, eligible=False)
    _insert_paper_strategy("s-thin")
    _insert_closed_paper_trades("s-thin", 12)
    verdict = evaluate_graduation_candidate(_strategy_row("s-thin"))
    assert not verdict["eligible"]
    assert any("probation entry checks failing" in r and "Edge covers costs" in r for r in verdict["reasons"])
    assert verdict["evidence"]["probation_failing"] == ["edge_covers_costs"]


def test_probation_check_error_fails_closed(forven_db, monkeypatch):
    import forven.probation as probation

    _patch_checklist(monkeypatch, ready=True)

    def boom(*a, **kw):
        raise RuntimeError("db locked")

    monkeypatch.setattr(probation, "entry_check", boom)
    _insert_paper_strategy("s-err")
    _insert_closed_paper_trades("s-err", 12)
    verdict = evaluate_graduation_candidate(_strategy_row("s-err"))
    assert not verdict["eligible"]
    assert any("failing closed" in r for r in verdict["reasons"])


def test_stale_pending_recommendation_is_withdrawn(forven_db, monkeypatch):
    _patch_checklist(monkeypatch, ready=True)
    _insert_paper_strategy("s-grad")
    _insert_closed_paper_trades("s-grad", 12)
    queue_graduation_recommendations()
    assert len(_pending_recommendations("s-grad")) == 1

    _patch_probation(monkeypatch, eligible=False)
    result = queue_graduation_recommendations()
    assert [w["strategy_id"] for w in result["withdrawn"]] == ["s-grad"]
    assert _pending_recommendations("s-grad") == []
    with get_db() as conn:
        row = conn.execute(
            "SELECT status, feedback FROM approvals WHERE approval_type = ? AND target_id = 's-grad'",
            (GRADUATION_APPROVAL_TYPE,),
        ).fetchone()
    assert row["status"] == "expired" and "no longer qualifies" in row["feedback"]


def test_eligible_pending_recommendation_is_kept(forven_db, monkeypatch):
    _patch_checklist(monkeypatch, ready=True)
    _insert_paper_strategy("s-grad")
    _insert_closed_paper_trades("s-grad", 12)
    queue_graduation_recommendations()
    result = queue_graduation_recommendations()
    assert result["withdrawn"] == []
    assert len(_pending_recommendations("s-grad")) == 1


@pytest.mark.parametrize("marker", ["forced_test_signal", "paper_test_simulation"])
def test_cost_gate_requires_complete_current_measurements(forven_db: object, marker: str) -> None:
    _insert_paper_strategy("s-cost-eligible", soak_days=10)
    _insert_closed_paper_trades("s-cost-eligible", 9)
    with get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=? WHERE id='s-cost-eligible-t1'", (json.dumps({marker: True}),))
        conn.execute("UPDATE trades SET entry_slippage_bps=NULL WHERE id='s-cost-eligible-t2'")
        conn.execute("UPDATE trades SET exit_slippage_bps=NULL WHERE id='s-cost-eligible-t3'")
        conn.execute("UPDATE trades SET closed_at=? WHERE id='s-cost-eligible-t4'", (_iso_days_ago(12),))
        conn.execute("UPDATE trades SET entry_slippage_bps='nan' WHERE id='s-cost-eligible-t5'")
    ok, reason, stats = check_measured_cost_gate("s-cost-eligible")
    assert not ok and "4/5" in reason
    assert stats["trades"] == 4 and stats["mean_round_trip_skew_bps"] == 2


def test_recommendation_uses_net_dollars_since_the_latest_paper_start(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_checklist(monkeypatch)
    _insert_paper_strategy("s-net", soak_days=20)
    _insert_closed_paper_trades("s-net", 12)
    with get_db() as conn:
        conn.execute("UPDATE trades SET pnl_usd=1, leverage=1, fill_entry_price=100, size=1, fees_pct=.02")
        conn.execute("UPDATE trades SET closed_at=?, pnl_usd=99 WHERE id='s-net-t0'", (_iso_days_ago(25),))
    verdict = evaluate_graduation_candidate(_strategy_row("s-net"))
    assert not verdict["eligible"] and "paper forward PnL is not positive" in verdict["reasons"]
    assert verdict["evidence"]["closed_paper_trades"] == 11
    assert verdict["evidence"]["paper_pnl_sum"] == -11


def test_legacy_approval_gives_current_guidance_without_changing_the_record_or_arm_state(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.control_plane.approvals import get_approval_context, get_approvals_list, post_approve_approval
    from forven.control_plane.models import ApprovalDecisionBody
    from forven.position_caps import read_caps

    _patch_checklist(monkeypatch)
    _insert_paper_strategy("s-review")
    _insert_closed_paper_trades("s-review", 12)
    aid = queue_graduation_recommendations()["queued"][0]["approval_id"]
    reason = "Evidence here. Approving records intent ONLY — start it with Start probation (or the typed GO-LIVE flow)."
    with get_db() as conn:
        conn.execute("UPDATE approvals SET reason=?, payload=? WHERE id=?", (
            reason, json.dumps({"executes_nothing": True, "next_step":
                                "operator starts probation (or the typed GO-LIVE flow) with the proposed cap"}), aid,
        ))
    for row in (get_approval_context(aid)["approval"], get_approvals_list(target_id="s-review")[0]):
        assert row["requires_go_live"] is False
        assert "Start probation" in row["reason"] and "GO-LIVE" not in row["reason"]
        assert "GO-LIVE" not in row["payload"]["next_step"]
    assert _pending_recommendations("s-review")[0]["reason"] == reason

    decision = post_approve_approval(aid, ApprovalDecisionBody(actor="operator"))
    assert decision["ok"] and decision["status"] == "approved" and not decision.get("target_stage")
    with get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id='s-review'").fetchone()[0] == "paper"
        assert not read_caps(conn)
        assert not conn.execute("SELECT 1 FROM strategy_probation").fetchone()
        assert not conn.execute("SELECT 1 FROM trades WHERE execution_type='live'").fetchone()


def test_fractional_lookback_and_cooldown_are_not_rounded_down(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_checklist(monkeypatch)
    _insert_paper_strategy("s-days")
    _insert_closed_paper_trades("s-days", 12)
    settings = {"graduation_skew_lookback_days": 2.5, "graduation_deny_cooldown_days": .5}
    with get_db() as conn:
        conn.execute("UPDATE trades SET closed_at=? WHERE strategy_id='s-days'", (_iso_days_ago(2.25),))
    assert check_measured_cost_gate("s-days", settings)[0]
    aid = queue_graduation_recommendations(settings)["queued"][0]["approval_id"]
    with get_db() as conn:
        conn.execute("UPDATE approvals SET status='denied', updated_at=? WHERE id=?", (_iso_days_ago(.25), aid))
    second = queue_graduation_recommendations(settings)
    assert second["queued"] == []
    assert second["skipped"] == [{"strategy_id": "s-days", "reason": "deny cooldown"}]


def test_unavailable_exit_cannot_count_as_zero_skew_for_graduation(forven_db: object) -> None:
    _insert_paper_strategy("s-no-benchmark")
    _insert_closed_paper_trades("s-no-benchmark", 8, entry_skew=0, exit_skew=0)
    with get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=?", ('{"exit_reference_unavailable":true}',))
    ok, _, stats = check_measured_cost_gate("s-no-benchmark")
    assert not ok and stats["trades"] == 0
