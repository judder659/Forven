"""The operator can send a flat paper strategy back only on the evidence just reviewed."""

from __future__ import annotations

from typing import Any

import pytest

from forven import brain, db, strategy_lifecycle
from tests.test_gate_plan import _insert_paper_strategy
from tests.test_probation import _trade


@pytest.fixture
def paper_book(forven_db: object) -> str:
    with db.get_db() as conn:
        _insert_paper_strategy(conn, "review")
    return "review"


def _assert_unchanged(sid: str) -> None:
    with db.get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (sid,)).fetchone()[0] == "paper"
        assert not conn.execute(
            "SELECT 1 FROM strategy_events WHERE strategy_id=? AND from_state='paper' AND to_state='gauntlet'", (sid,),
        ).fetchone()


@pytest.mark.parametrize("change", [
    "source", "stay", "admission", "parameters", "close", "metrics", "released", "correction",
])
def test_batch_uses_one_initial_snapshot_for_all_items(
    paper_book: str, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    with db.get_db() as conn:
        _insert_paper_strategy(conn, "first")
        if change == "released":
            conn.execute(
                "INSERT INTO portfolio_positions(trade_id,asset,direction,strategy,risk_pct,execution_type)"
                " VALUES ('held','ETH','long',?,0.1,'paper')", (paper_book,),
            )
        elif change == "correction":
            conn.execute(
                """INSERT INTO backtest_results(result_id,strategy_id,result_type,symbol,timeframe,
                                                metrics_json,config_json,created_at)
                   VALUES ('reference',?,'backtest','ETH','1h','{}','{}',datetime('now'))""", (paper_book,),
            )
    original = brain.transition_stage

    def delay(**kwargs: Any) -> dict:
        result = original(**kwargs)
        if kwargs["strategy_id"] == "first":
            if change == "close":
                _trade(paper_book, tid="late")
            else:
                with db.get_db() as conn:
                    conn.execute({
                        "source": "UPDATE strategies SET stage='gauntlet',status='gauntlet' WHERE id='review'",
                        "stay": "UPDATE strategies SET stage_changed_at=datetime('now') WHERE id='review'",
                        "admission": "INSERT INTO strategy_events(strategy_id,from_state,to_state,actor) "
                                     "VALUES ('review','gauntlet','paper','ui')",
                        "parameters": "UPDATE strategies SET params='{\"period\":22}' WHERE id='review'",
                        "metrics": "UPDATE strategies SET metrics='{\"total_trades\":99}' WHERE id='review'",
                        "released": "DELETE FROM portfolio_positions WHERE trade_id='held'",
                        "correction": "UPDATE backtest_results SET metrics_json='{\"total_trades\":1}' "
                                      "WHERE result_id='reference'",
                    }[change])
        return result

    monkeypatch.setattr(brain, "transition_stage", delay)
    result = strategy_lifecycle.batch_transition_strategies(["first", paper_book], "gauntlet", "Recheck")
    assert not result["ok"] and result["transitioned"] == ["first"]
    assert result["failed"][0]["id"] == paper_book
    assert result["failed"][0]["reason_code"] in {"lifecycle_conflict", "stale_validation"}
    if change != "source":
        _assert_unchanged(paper_book)


@pytest.mark.parametrize("status", ["pending", "pending_approval", "running", "approved"])
def test_outstanding_promotion_blocks_a_paper_return(paper_book: str, status: str) -> None:
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO approvals(approval_type,target_type,target_id,requested_status,status,
                                      created_at,updated_at,decided_at)
               VALUES ('strategy_promotion_approval','strategy',?,'live_graduated',?,
                       datetime('now'),datetime('now'),datetime('now'))""",
            (paper_book, status),
        )
    result = strategy_lifecycle.batch_transition_strategies([paper_book], "gauntlet", "Recheck")
    assert not result["ok"] and "approval" in result["failed"][0]["error"]
    _assert_unchanged(paper_book)


def test_completed_old_promotion_does_not_block_a_single_operator_return(paper_book: str) -> None:
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO approvals(approval_type,target_type,target_id,requested_status,status,
                                      created_at,updated_at,decided_at)
               VALUES ('strategy_promotion_approval','strategy',?,'paper','approved',
                       datetime('now','-10 days'),datetime('now','-10 days'),datetime('now','-10 days'))""",
            (paper_book,),
        )
    result = strategy_lifecycle.transition_lifecycle_strategy(
        strategy_lifecycle.LifecycleTransitionBody(strategy_id=paper_book, to_state="gauntlet", actor="ui"),
    )
    assert result["ok"]
    with db.get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id=?", (paper_book,)).fetchone()[0] == "gauntlet"


@pytest.mark.parametrize("kind", ["open", "legacy", "reservation", "unknown", "fill", "reconcile", "probation", "close"])
def test_paper_return_rechecks_exposure_and_evidence_under_the_writer(
    paper_book: str, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    original = brain._requires_operator_dethrone_approval
    changes = []

    def race(current: str, target: str) -> bool:
        if not changes:
            changes.append((current, target))
            if kind == "reservation":
                with db.get_db() as conn:
                    conn.execute(
                        "INSERT INTO portfolio_positions(trade_id,asset,direction,strategy,risk_pct,execution_type)"
                        " VALUES ('reserved','ETH','long',?,0.1,'paper')", (paper_book,),
                    )
            elif kind == "probation":
                with db.get_db() as conn:
                    conn.execute("INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES (?,'active',5)",
                                 (paper_book,))
            else:
                status = {"unknown": "UNKNOWN", "fill": "FAILED", "reconcile": "FAILED", "close": "CLOSED"}
                _trade(paper_book, tid="late", status=status.get(kind, "OPEN"))
                with db.get_db() as conn:
                    if kind == "legacy":
                        conn.execute("UPDATE trades SET strategy_id='' WHERE id='late'")
                    if kind == "fill":
                        conn.execute("UPDATE trades SET fill_entry_price=20 WHERE id='late'")
                    if kind == "reconcile":
                        conn.execute("UPDATE trades SET signal_data='{\"pending_open_reconcile\":true}' WHERE id='late'")
        return original(current, target)

    monkeypatch.setattr(brain, "_requires_operator_dethrone_approval", race)
    result = strategy_lifecycle.promote_strategy(
        paper_book, strategy_lifecycle.StrategyPromoteBody(to_status="gauntlet", from_status="paper"),
    )
    assert changes == [("paper", "gauntlet")]
    assert not result["ok"] and result["reason_code"] in {"stale_validation", "paper_position_held"}
    _assert_unchanged(paper_book)
