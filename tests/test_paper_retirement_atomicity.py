"""The paper sweep can archive only the stay and fills it reviewed."""

from __future__ import annotations

import json
from typing import Any

import pytest

from forven import brain, db, evolution, paper_pool
from tests.test_gate_plan import _insert_forward_trades, _insert_paper_strategy
from tests.test_probation import _trade


@pytest.fixture
def loser(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    closed: list[str] = []
    monkeypatch.setattr("forven.trade_state.close_open_paper_trades_for_strategy",
                        lambda sid, **kw: closed.append(sid) or {})
    with db.get_db() as conn:
        _insert_paper_strategy(conn, "book", days=100)
        _insert_forward_trades(conn, "book", [-0.17])
    return closed


@pytest.mark.parametrize("change", [
    "net", "price", "time", "incomplete", "new_close", "open", "open_legacy", "position_changed",
    "position_closed", "reentry", "admission", "owner", "params", "approval", "pending", "probation",
    "thresholds", "coins", "approved", "inherited_baseline",
])
def test_writer_defers_changes_after_the_retirement_decision(
    loser: list[str], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from forven.multi_coin import kv_key

    if change in {"position_changed", "position_closed"}:
        _trade("book", tid="position", status="OPEN")
    if change == "inherited_baseline":
        with db.get_db() as conn:
            conn.execute("""INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,details_json)
                            VALUES ('book','live','live','api', ?), ('book','live','paper','brain','{}')""",
                         (json.dumps({"event": "live_execution_baseline",
                                      "execution_validation": {"verified": True, "result_id": "earlier"}}),))
    original = brain._requires_operator_dethrone_approval
    races = []

    def change_before_writer(current: str, target: str) -> bool:
        # Inside transition_stage, after reading its own strategy snapshot
        # but before BEGIN IMMEDIATE. A second connection can still commit.
        if races:
            return original(current, target)
        races.append((current, target))
        if change in {"open", "open_legacy", "new_close"}:
            _trade("book", tid="late", status="CLOSED" if change == "new_close" else "OPEN")
            if change == "open_legacy":
                with db.get_db() as conn:
                    conn.execute("UPDATE trades SET strategy_id='' WHERE id='late'")
        elif change == "thresholds":
            db.kv_set("forven:pipeline_thresholds", {"paper_pool": {"retire_enabled": False}})
        elif change == "coins":
            db.kv_set(kv_key("book"), {"coins": ["ETH", "BTC"]})
        elif change in {"approval", "pending", "approved"}:
            with db.get_db() as conn:
                conn.execute(
                    """INSERT INTO approvals(approval_type,target_id,status,created_at,updated_at)
                       VALUES ('promote','book',?,datetime('now'),datetime('now'))""",
                    ("pending_approval" if change == "approval" else change,),
                )
        else:
            with db.get_db() as conn:
                conn.execute({
                    "net": "UPDATE trades SET net_pnl_pct=0.01",
                    "price": "UPDATE trades SET fill_exit_price=107",
                    "time": "UPDATE trades SET closed_at=opened_at",
                    "incomplete": "UPDATE trades SET signal_data=json_set(signal_data,'$.close_incomplete',1)",
                    "position_changed": "UPDATE trades SET size=2 WHERE id='position'",
                    "position_closed": "UPDATE trades SET status='CLOSED',closed_at=opened_at WHERE id='position'",
                    "reentry": "UPDATE strategies SET stage_changed_at=datetime('now') WHERE id='book'",
                    "admission": "INSERT INTO strategy_events(strategy_id,from_state,to_state) VALUES ('book','gauntlet','paper')",
                    "inherited_baseline": "UPDATE strategy_events SET details_json='{}' WHERE to_state='live'",
                    "owner": "UPDATE strategies SET owner='recent-owner' WHERE id='book'",
                    "params": """UPDATE strategies SET params='{"length":44}' WHERE id='book'""",
                    "probation": "INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES ('book','active',10)",
                }[change])
        return original(current, target)

    monkeypatch.setattr(brain, "_requires_operator_dethrone_approval", change_before_writer)
    [entry] = evolution.paper_retire_sweep()
    assert races == [("paper", "archived")]
    assert entry["code"] == "drawdown" and entry["result"].startswith("blocked:")
    assert not loser
    with db.get_db() as conn:
        assert conn.execute("SELECT stage FROM strategies WHERE id='book'").fetchone()[0] == "paper"
        assert not conn.execute("SELECT 1 FROM strategy_events WHERE to_state='archived'").fetchone()


@pytest.mark.parametrize("before_writer", [True, False])
def test_operator_archive_is_not_reported_as_a_retirement(
    loser: list[str], monkeypatch: pytest.MonkeyPatch, before_writer: bool,
) -> None:
    module, name = (brain, "_requires_operator_dethrone_approval") if before_writer else (evolution, "transition_stage")
    original = getattr(module, name)

    def archived(*args: Any, **kwargs: Any) -> Any:
        with db.get_db() as conn:
            conn.execute("UPDATE strategies SET stage='archived', status_reason='manual' WHERE id='book'")
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, archived)
    [entry] = evolution.paper_retire_sweep()
    assert entry["result"].startswith("blocked:")
    assert not loser


def test_new_activity_in_a_legacy_ledger_prevents_idle_retirement(
    loser: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    with db.get_db() as conn:
        conn.execute("DELETE FROM trades")
    original = evolution.transition_stage

    def fill(*args: Any, **kwargs: Any) -> dict:
        _trade("book", tid="legacy")
        with db.get_db() as conn:
            conn.execute("UPDATE trades SET strategy_id='' WHERE id='legacy'")
        return original(*args, **kwargs)

    monkeypatch.setattr(evolution, "transition_stage", fill)
    [entry] = evolution.paper_retire_sweep()
    assert entry["code"] == "idle" and entry["result"].startswith("blocked:")
    assert evolution.paper_retire_sweep() == []
    assert not loser


def test_current_losses_with_an_existing_position_still_retire_after_unrelated_writes(
    loser: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _trade("book", tid="position", status="OPEN")
    original = evolution.transition_stage

    def other_book(*args: Any, **kwargs: Any) -> dict:
        _trade("other", tid="other")
        db.kv_set("unrelated-setting", True)
        return original(*args, **kwargs)

    monkeypatch.setattr(evolution, "transition_stage", other_book)
    [entry] = evolution.paper_retire_sweep()
    assert entry["code"] == "drawdown" and entry["result"] == "archived"
    assert loser == ["book"]


@pytest.mark.parametrize("change", ["verdict", "settings", "none"])
def test_independent_holdout_failure_remains_authoritative_only_while_current(
    loser: list[str], monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    with db.get_db() as conn:
        conn.execute("UPDATE trades SET signal_data=json_set(signal_data,'$.close_incomplete',1)")
        conn.execute("""INSERT INTO backtest_results(result_id,strategy_id,result_type,metrics_json)
                        VALUES ('test','book','holdout','{"verdict":"FAIL"}')""")
    monkeypatch.setattr("forven.robustness.engine.holdout_state",
                        lambda *a, **kw: {"state": "fail", "result_id": "test"})
    original = evolution.transition_stage

    def before_write(*args: Any, **kwargs: Any) -> dict:
        if change == "verdict":
            with db.get_db() as conn:
                conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id='test'",
                             (json.dumps({"verdict": "PASS"}),))
        if change == "settings":
            db.kv_set("forven:settings", {"research_settings": {"research_holdout": {"paper_mode": "off"}}})
        return original(*args, **kwargs)

    monkeypatch.setattr(evolution, "transition_stage", before_write)
    [entry] = evolution.paper_retire_sweep()
    assert entry["code"] == "holdout_fail"
    assert (entry["result"] == "archived") == (change == "none")
    assert loser == (["book"] if change == "none" else [])


def test_retirement_actor_cannot_archive_without_a_current_snapshot(loser: list[str]) -> None:
    result = brain.transition_stage("book", "archived", actor=paper_pool.RETIREMENT_ACTOR, force=True)
    assert result["to"] == "paper" and result["reason_code"] == "stale_validation"
    assert not loser


@pytest.mark.parametrize("rule", ["idle", "sequential_fail"])
@pytest.mark.parametrize("edited", [True, False])
def test_a_backtest_only_supports_retirement_while_unchanged(
    loser: list[str], monkeypatch: pytest.MonkeyPatch, rule: str, edited: bool,
) -> None:
    with db.get_db() as conn:
        conn.execute("DELETE FROM trades")
        conn.execute("""INSERT INTO backtest_results(result_id,strategy_id,result_type,metrics_json,config_json)
                        VALUES ('report','book','backtest','{"total_trades":100}', '{}')""")
        if rule == "sequential_fail":
            _insert_forward_trades(conn, "book", [0.01] * 4)
    if rule == "idle":
        monkeypatch.setattr("forven.probation._binding", lambda row: (
            {"result_id": "report", "timeframe": "1h", "trade_mode": "both"}, None,
        ))
    else:
        monkeypatch.setattr("forven.policy.evaluate_live_evidence", lambda *a, **kw: {"state": "fail"})
    original = evolution.transition_stage

    def correct(*args: Any, **kwargs: Any) -> dict:
        with db.get_db() as conn:
            conn.execute("""UPDATE backtest_results SET metrics_json='{"total_trades":1}' WHERE result_id='report'""")
        return original(*args, **kwargs)

    if edited:
        monkeypatch.setattr(evolution, "transition_stage", correct)
    [entry] = evolution.paper_retire_sweep({"paper_trading": {"live_min_forward_trades": 3}})
    assert entry["code"] == rule and (entry["result"] == "archived") == (not edited)
    assert loser == ([] if edited else ["book"])


def test_retirement_version_uses_strategy_indexes_and_read_only_queries(loser: list[str]) -> None:
    with db.get_db() as conn:
        [book] = paper_pool.paper_rows(conn)
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        _, rules = paper_pool.retirement_settings(conn)
        assert paper_pool.retirement_version(conn, book, rules)
        paper_pool.retirement_holdout_version(conn, book["id"])
        paper_pool.retirement_reference(conn, book["id"])
        conn.set_trace_callback(None)
        assert not conn.in_transaction
        assert all(query.strip().startswith("SELECT") for query in statements)
        plans = [item[-1] for query in statements for item in conn.execute("EXPLAIN QUERY PLAN " + query)]
        assert any("idx_trades_strategy_id " in step for step in plans)
        assert any("idx_trades_strategy " in step for step in plans)
        assert sum("idx_backtest_results_strategy_id" in step for step in plans) >= 2
        assert not any(step.startswith("SCAN trades") for step in plans)


def test_idle_archive_is_not_a_measured_loss(loser: list[str]) -> None:
    with db.get_db() as conn:
        conn.execute("DELETE FROM trades")
    [entry] = evolution.paper_retire_sweep()
    assert entry["code"] == "idle" and entry["result"] == "archived"
    with db.get_db() as conn:
        row = conn.execute("SELECT stage,status_reason FROM strategies WHERE id='book'").fetchone()
        assert row["stage"] == "archived"
        assert row["status_reason"].startswith("untestable:paper_idle")
        details = conn.execute("SELECT details_json FROM strategy_events WHERE strategy_id='book' "
                               "AND to_state='archived' ORDER BY rowid DESC LIMIT 1").fetchone()
        assert json.loads(details[0])["motion"] == "untestable"
