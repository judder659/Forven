"""Bind live evidence repairs to the strategy and report an operator reviewed."""

from __future__ import annotations

import json
import sqlite3

import pytest

from forven import brain
from forven.db import get_db
from tests.test_promotion_execution_contract import _live_baseline_fixture


def test_parameter_review_is_held_until_the_write_and_receipt_commit(forven_db: object) -> None:
    row, _ = _live_baseline_fixture()
    sid = row["id"]
    original = json.loads(row["params"])
    changed = {**original, "rsi_period": 25}
    calls = []

    def review(conn: sqlite3.Connection) -> None:
        assert conn.in_transaction
        assert json.loads(conn.execute("SELECT params FROM strategies WHERE id=?", (sid,)).fetchone()[0]) == original
        calls.append(conn)

    def receipt(conn: sqlite3.Connection) -> None:
        assert calls == [conn] and conn.in_transaction
        assert json.loads(conn.execute("SELECT params FROM strategies WHERE id=?", (sid,)).fetchone()[0]) == changed
        raise ValueError("audit unavailable")

    with pytest.raises(ValueError, match="audit unavailable"):
        brain.update_strategy_params(sid, changed, actor="ui", before_update=review, apply_pin=receipt)
    with get_db() as conn:
        assert json.loads(conn.execute("SELECT params FROM strategies WHERE id=?", (sid,)).fetchone()[0]) == original


@pytest.fixture(autouse=True)
def _registered_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.strategies import registry
    from forven.strategies.builtin.rsi_momentum import RSIMomentumStrategy

    registry.discover(include_custom=False)
    monkeypatch.setitem(registry._TYPE_MAP, "rsi_momentum", RSIMomentumStrategy)


@pytest.mark.parametrize("change", [
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.what_if',1)",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.offline_example',1)",
    "INSERT INTO backtest_result_trash SELECT result_id,datetime('now') FROM backtest_results",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.status','expired')",
    "UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.status','submitted')",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.engine_version',2)",
    "UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.engine_version',2)",
    "UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.execution_identity','other')",
    "UPDATE backtest_results SET config_json=json_remove(config_json,'$.data_fingerprint',"
    "'$.data_fingerprint_detail','$.data_fingerprint_version')",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.data_fingerprint_version',2)",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.data_fingerprint','stale')",
    "UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.execution_contract',json('{}'))",
    "UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.total_trades',json('true'))",
    "UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.total_trades',1.25)",
    "UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.total_trades','invalid')",
    "UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.total_trades',json('[1]'))",
    "UPDATE backtest_results SET timeframe='2h'",
    "UPDATE backtest_results SET symbol='BTC/USDT'",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.lifecycle_strategy_id','other')",
    "UPDATE backtest_results SET config_json=json_set(config_json,'$.params',json('{\"rsi_period\":701}'))",
    "INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,created_at) "
    "SELECT id,'live_graduated','archived','ui',datetime('now') FROM strategies",
    "DELETE FROM strategy_events",
])
def test_noncanonical_reports_are_neither_offered_nor_accepted(forven_db: object, change: str) -> None:
    from forven.strategies.execution_check import accept_backtest, execution_check

    row, result = _live_baseline_fixture()
    sid = row["id"]
    with get_db() as conn:
        conn.execute(change)
    check = execution_check(sid)
    assert check["candidates"] == [] and not check["actions"]["accept_backtest"]
    with pytest.raises(ValueError):
        accept_backtest(sid, result, reason="Review current report")
    assert not execution_check(sid)["executable"]


def test_review_rechecks_the_fingerprint_after_listing(forven_db: object, monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import data_provenance
    from forven.strategies.execution_check import accept_backtest, execution_check

    row, result = _live_baseline_fixture()
    sid = row["id"]
    assert execution_check(sid)["candidates"]

    def unreadable(symbol: str, timeframe: str) -> None:
        raise OSError("temporary data outage")

    with monkeypatch.context() as patch:
        patch.setattr(data_provenance, "data_fingerprint", unreadable)
        with pytest.raises(ValueError, match="could not be verified"):
            accept_backtest(sid, result, reason="Review current report")
        assert not execution_check(sid)["candidates"]
    assert execution_check(sid)["candidates"]
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,'$.data_fingerprint','changed')")
    with pytest.raises(ValueError, match="fingerprint"):
        accept_backtest(sid, result, reason="Review current report")
    assert not execution_check(sid)["executable"]


@pytest.mark.parametrize("edit", [
    "quote", "identity_symbol", "identity_timeframe", "metric_symbol", "strategy_quote", "malformed_cadence",
])
def test_execution_review_rejects_conflicting_data_after_listing(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, edit: str,
) -> None:
    from forven import data_provenance
    from forven.dataeng.quality_gate import dataset_fingerprint
    from forven.strategies.execution_check import accept_backtest, execution_check

    current = {"funding_rate": {"cadence_h": 1.0, "scale": "e-4"}}
    monkeypatch.setattr(data_provenance, "data_fingerprint",
                        lambda *_: (data_provenance._semantics_digest(current), current))
    row, result = _live_baseline_fixture()
    sid = row["id"]
    assert execution_check(sid)["candidates"]
    with get_db() as conn:
        config = json.loads(conn.execute(
            "SELECT config_json FROM backtest_results WHERE result_id=?", (result,),
        ).fetchone()[0])
        if edit == "quote":
            config["symbol"] = "ETH/USDC"
        elif edit == "identity_symbol":
            config["data_identity"] = dataset_fingerprint("BTC/USDT", "1h")
        elif edit == "identity_timeframe":
            config["data_identity"] = dataset_fingerprint("ETH/USDT", "1d")
        elif edit == "metric_symbol":
            conn.execute("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.symbol','ETH/USDC') "
                         "WHERE result_id=?", (result,))
        elif edit == "strategy_quote":
            conn.execute("UPDATE strategies SET symbol='ETH/USDC' WHERE id=?", (sid,))
            conn.execute("UPDATE backtest_results SET symbol='ETH' WHERE result_id=?", (result,))
        else:
            # Even a matching digest cannot turn a boolean into a one-hour cadence.
            detail = config["data_fingerprint_detail"]
            detail["funding_rate"]["cadence_h"] = True
            config["data_fingerprint"] = data_provenance._semantics_digest(detail)
        conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id=?", (json.dumps(config), result))

    check = execution_check(sid)
    assert not check["candidates"] and not check["actions"]["accept_backtest"]
    with pytest.raises(ValueError, match="market|timeframe|fingerprint"):
        accept_backtest(sid, result, reason="Review the saved report")
    assert not execution_check(sid)["executable"]


@pytest.mark.parametrize("symbol", ["ETH", "ETH/USDT", "ETH/USDT:USDT"])
def test_execution_review_keeps_matching_market_and_stored_pair_name(forven_db: object, symbol: str) -> None:
    from forven.dataeng.quality_gate import dataset_fingerprint
    from forven.strategies.execution_check import accept_backtest, execution_check

    row, result = _live_baseline_fixture()
    identity = dataset_fingerprint("ETH", "1h")
    assert identity["symbol"] == "ETH-USDT"
    with get_db() as conn:
        conn.execute(
            "UPDATE backtest_results SET config_json=json_set(config_json,'$.symbol',?,'$.data_identity',json(?)) "
            "WHERE result_id=?", (symbol, json.dumps(identity), result),
        )
    assert execution_check(row["id"])["candidates"]
    accept_backtest(row["id"], result, reason="Review the saved report")
    assert execution_check(row["id"])["executable"]


def _engine_hold() -> tuple[str, str]:
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION
    from tests.test_execution_check import _accepted_live, _persist_backtest

    row, original_id = _accepted_live()
    sid = row["id"]
    with get_db() as conn:
        conn.execute(
            "UPDATE strategy_events SET details_json=json_set(details_json,"
            "'$.execution_validation.contract.engine_version',?) WHERE strategy_id=? AND from_state=to_state",
            (BACKTEST_ENGINE_VERSION - 1, sid),
        )
        conn.execute(
            "UPDATE backtest_results SET config_json=json_set(config_json,"
            "'$.execution_contract.engine_version',?) WHERE result_id=?",
            (BACKTEST_ENGINE_VERSION - 1, original_id),
        )
    _persist_backtest(sid, "fresh", json.loads(row["params"]))
    return sid, original_id


def _assert_report_blocked(sid: str, original: str, reason: str) -> None:
    from forven.strategies import live_revalidation
    from forven.strategies.execution_check import accept_backtest, execution_check

    check = execution_check(sid)
    assert not check["executable"] and not check["actions"]["accept_backtest"]
    assert not check["candidates"] and reason in check["candidate_block"]
    # Even a current digest is not permission to bypass eligibility on the write path.
    with get_db() as conn:
        row = dict(conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone())
        result = conn.execute("SELECT * FROM backtest_results WHERE result_id='fresh'").fetchone()
        accepted = live_revalidation.accepted_live_baseline(conn, row)
        context = live_revalidation.review_context(conn, row, accepted)
        digest = live_revalidation.backtest_review_id(context, result)
    with pytest.raises(ValueError, match=reason):
        accept_backtest(sid, "fresh", reason="Review engine repair", review_id=digest)
    assert execution_check(sid)["accepted"]["result_id"] == original


@pytest.mark.parametrize("field,value", [
    ("leverage", 5), ("fee_bps", 0), ("slippage_bps", 0), ("initial_capital", 50000),
    ("trade_mode", "both"), ("regime_gate", True), ("warmup", 100),
    ("execution_controls", {"sizing_mode": "fixed", "fixed_size": 500, "stop_loss_pct": 5}),
    ("include_funding", False),
])
def test_engine_repair_cannot_change_accepted_execution(
    forven_db: object, field: str, value: object,
) -> None:
    sid, original = _engine_hold()
    with get_db() as conn:
        if field == "include_funding":
            conn.execute(
                "UPDATE strategy_events SET details_json=json_set(details_json,"
                "'$.execution_validation.contract.include_funding',json('true')) WHERE from_state=to_state",
            )
        conn.execute(
            "UPDATE backtest_results SET config_json=json_set(config_json,?,json(?)) WHERE result_id='fresh'",
            ("$.execution_contract." + field, json.dumps(value)),
        )
    _assert_report_blocked(sid, original, field)


@pytest.mark.parametrize("change,reason", [
    ("UPDATE backtest_results SET start_date=NULL WHERE result_id='fresh'", "window"),
    ("UPDATE backtest_results SET end_date='2024-01-01' WHERE result_id='fresh'", "window"),
    ("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.out_of_sample.total_trades',0)"
     " WHERE result_id='fresh'", "scored trades"),
    ("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.out_of_sample.total_trades',12,"
     "'$.out_of_sample.total_return_pct',-0.1) WHERE result_id='fresh'", "total_return_pct"),
    ("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.out_of_sample.total_trades',12,"
     "'$.out_of_sample.start_date','2024-12-31','$.out_of_sample.end_date','2025-12-31') "
     "WHERE result_id='fresh'", "window"),
    ("UPDATE backtest_results SET config_json=json_set(config_json,'$.fee_bps',0) WHERE result_id='fresh'",
     "fee_bps"),
    ("UPDATE backtest_results SET config_json=json_set(config_json,'$.scope','selection_only') "
     "WHERE result_id='fresh'", "selection"),
    ("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.scope','paper_only') "
     "WHERE result_id='fresh'", "paper"),
    ("UPDATE gauntlet_steps SET result_id='fresh' WHERE step_key='quick_screen'", "selection"),
    ("INSERT INTO strategy_events(strategy_id,from_state,to_state,actor,details_json) "
     "SELECT id,'paper','paper','paper_engine_revalidation',json_object('event','paper_engine_revalidation',"
     "'execution_validation',json_object('scope','paper_only','result_id','fresh')) FROM strategies", "paper"),
])
def test_engine_review_rejects_contradictory_or_restricted_evidence(
    forven_db: object, change: str, reason: str,
) -> None:
    sid, original = _engine_hold()
    with get_db() as conn:
        assert conn.execute(change).rowcount == 1
    _assert_report_blocked(sid, original, reason)


def test_engine_review_distinguishes_a_new_period_from_overlapping_samples(forven_db: object) -> None:
    from forven.strategies.execution_check import execution_check

    sid, original = _engine_hold()
    report = {
        "scored_window": "split", "total_trades": 12,
        "in_sample": {"start_date": "2025-01-01", "end_date": "2025-10-01"},
        "out_of_sample": {"start_date": "2025-10-01", "end_date": "2025-12-31", "total_trades": 12},
    }
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id='fresh'", (json.dumps(report),))
    _assert_report_blocked(sid, original, "window")
    report["in_sample"]["end_date"] = "2025-09-30T23:00:00Z"
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=? WHERE result_id='fresh'", (json.dumps(report),))
    check = execution_check(sid)
    assert [c["evaluation_start"] for c in check["candidates"]] == ["2025-10-01"]
    assert not check["executable"] and check["accepted"]["result_id"] == original


@pytest.mark.parametrize("path", ["$.execution_contract.params._asset", "$.params._asset"])
@pytest.mark.parametrize("other", ["BTC", "ETH/USDC"])
def test_asset_excluded_from_parameter_hash_must_still_match_the_live_market(
    forven_db: object, path: str, other: str,
) -> None:
    from forven.strategies.execution_check import execution_check

    sid, original = _engine_hold()
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,?,?) "
                     "WHERE result_id='fresh'", (path, other))
    _assert_report_blocked(sid, original, "asset")
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,?,'ETH/USDT') "
                     "WHERE result_id='fresh'", (path,))
    assert [c["result_id"] for c in execution_check(sid)["candidates"]] == ["fresh"]


def test_direct_replacement_after_review_cannot_bypass_unchanged_settings(forven_db: object) -> None:
    from forven.strategies.execution_check import accept_backtest, execution_check
    from tests.test_execution_check import _persist_backtest

    sid, _ = _engine_hold()
    review = execution_check(sid)
    approved = accept_backtest(sid, "fresh", reason="Review", review_id=review["candidates"][0]["review_id"])
    assert approved["executable"]
    _persist_backtest(sid, "override", approved["current_params"])
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET config_json=json_set(config_json,"
                     "'$.execution_contract.leverage',10) WHERE result_id='override'")
    with pytest.raises(ValueError, match="leverage"):
        accept_backtest(sid, "override", reason="Replace current report")
    assert execution_check(sid)["accepted"]["result_id"] == "fresh"


def test_fresh_engine_repair_requires_a_current_operator_review(forven_db: object) -> None:
    from fastapi.testclient import TestClient

    from forven.api import app
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION
    from forven.strategies.execution_contract import current_execution_error

    sid, original = _engine_hold()
    client = TestClient(app)
    path = f"/api/strategies/{sid}/execution-check"
    check = client.get(path).json()
    assert not check["executable"] and check["kind"] == "engine_changed"
    assert check["engine_version"] == BACKTEST_ENGINE_VERSION
    assert check["accepted"]["engine_version"] == BACKTEST_ENGINE_VERSION - 1
    assert check["restore_review_id"] is None and not check["actions"]["restore"]
    assert check["accepted"]["result_id"] == original
    assert [c["result_id"] for c in check["candidates"]] == ["fresh"]
    candidate = check["candidates"][0]
    assert candidate["engine_version"] == BACKTEST_ENGINE_VERSION and len(candidate["review_id"]) == 64
    assert candidate["fee_bps"] == 3 and candidate["slippage_bps"] == 1
    assert candidate["initial_capital"] == 10000 and candidate["trade_mode"] == "long_only"
    assert candidate["include_funding"] is False
    assert candidate["funding_complete"] is None and candidate["funding_coverage_pct"] is None
    assert candidate["evaluation_start"] is candidate["evaluation_end"] is candidate["scored_window"] is None
    payload = {"result_id": "fresh", "reason": "Reviewed execution only"}
    assert client.post(f"{path}/accept", json=payload).status_code == 409
    assert client.post(f"{path}/accept", json={**payload, "review_id": "invalid"}).status_code == 422
    assert "engine changed" in current_execution_error(sid, original)
    saved = client.post(f"{path}/accept", json={**payload, "review_id": candidate["review_id"]})
    assert saved.status_code == 200 and saved.json()["executable"] is True
    assert current_execution_error(sid, "fresh") is None
    with get_db() as conn:
        events = conn.execute("SELECT * FROM strategy_events WHERE strategy_id=? ORDER BY id", (sid,)).fetchall()
        assert len(events) == 3
        event = events[-1]
        assert event["actor"] == "ui" and event["from_state"] == event["to_state"] == "live_graduated"
        assert event["reason"] == payload["reason"]
        assert json.loads(event["details_json"])["research_gates_revalidated"] is False


def test_only_operator_can_review_or_save_and_replaced_reports_are_rejected(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi.testclient import TestClient

    from forven.api import app

    sid, _ = _engine_hold()
    path = f"/api/strategies/{sid}/execution-check"
    monkeypatch.setenv("FORVEN_API_KEY", "review-reader-fixture")
    monkeypatch.setenv("FORVEN_OPERATOR_KEY", "review-writer-fixture")
    client = TestClient(app, headers={"x-api-key": "review-reader-fixture"})
    payload = {"result_id": "fresh", "reason": "Reviewed"}
    assert client.get(path).status_code == 401
    assert client.post(f"{path}/accept", json=payload).status_code == 401
    assert client.post(f"{path}/restore", json={"reason": "Undo"}).status_code == 401
    client.headers["x-operator-key"] = "review-writer-fixture"
    review = client.get(path).json()["candidates"][0]
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json=json_set(metrics_json,'$.total_trades',8) "
                     "WHERE result_id='fresh'")
    old = client.post(f"{path}/accept", json={**payload, "review_id": review["review_id"]})
    assert old.status_code == 409 and "Refresh" in old.json()["detail"]
    current = client.get(path).json()
    assert not current["executable"]
    assert current["candidates"][0]["trades"] == 8
    assert review["review_id"] != current["candidates"][0]["review_id"]


@pytest.mark.parametrize("change", ["account", "network", "admission", "probation", "age"])
def test_engine_repair_cannot_reuse_reviews_after_the_book_changes(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    from forven.api_domains import trading
    from forven.strategies.execution_check import accept_backtest, execution_check

    sid, _ = _engine_hold()
    monkeypatch.setattr(trading, "current_account_scope", lambda: "synthetic-original-scope")
    monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: True)
    review = execution_check(sid)
    assert "synthetic-original-scope" not in json.dumps(review)
    if change == "account":
        monkeypatch.setattr(trading, "current_account_scope", lambda: "synthetic-replaced-scope")
    elif change == "network":
        monkeypatch.setattr(trading, "_resolve_exchange_testnet", lambda: False)
    else:
        with get_db() as conn:
            if change == "admission":
                conn.execute(
                    "INSERT INTO strategy_events (strategy_id,from_state,to_state,actor,created_at) "
                    "VALUES (?,'paper','live_graduated','user',datetime('now'))", (sid,),
                )
            elif change == "probation":
                conn.execute("INSERT INTO strategy_probation(strategy_id,state,size_pct) VALUES (?,'running',5)", (sid,))
            else:
                conn.execute("UPDATE backtest_results SET created_at='2000-01-01' WHERE result_id='fresh'")
    with pytest.raises(ValueError, match="Refresh"):
        accept_backtest(sid, "fresh", reason="Reviewed", review_id=review["candidates"][0]["review_id"])
    assert not execution_check(sid)["executable"]
    if change == "age":
        assert execution_check(sid)["candidates"] == []
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM strategy_events WHERE from_state=to_state").fetchone()[0] == 1


def test_live_demotion_can_carry_a_paper_snapshot_but_never_reauthorize_live(forven_db: object) -> None:
    from forven.strategies.execution_check import execution_check
    from tests.test_execution_check import _accepted_live
    from tests.test_promotion_execution_contract import _demote_to_paper

    row, _ = _accepted_live()
    sid = row["id"]
    _demote_to_paper(sid)
    assert execution_check(sid)["executable"]
    with get_db() as conn:
        conn.execute("UPDATE strategies SET stage='live_graduated' WHERE id=?", (sid,))
        conn.execute(
            "INSERT INTO strategy_events (strategy_id,from_state,to_state,actor,created_at) "
            "VALUES (?,'paper','live_graduated','user',datetime('now'))", (sid,),
        )
    assert not execution_check(sid)["executable"]


@pytest.mark.parametrize("path,value", [
    ("execution_validation.verified", "false"),
    ("execution_validation.scope", "paper_only"),
    ("live_admission_event_id", 0),
    ("research_gates_revalidated", 1),
])
def test_malformed_replacement_cannot_fall_through_to_paper(
    forven_db: object, path: str, value: object,
) -> None:
    from forven.strategies.execution_check import execution_check
    from tests.test_execution_check import _accepted_live

    row, _ = _accepted_live()
    sid = row["id"]
    with get_db() as conn:
        conn.execute(
            "INSERT INTO strategy_events(id,strategy_id,from_state,to_state,actor,details_json) "
            "SELECT -1,strategy_id,'gauntlet','paper','system',details_json FROM strategy_events "
            "WHERE from_state=to_state AND strategy_id=?", (sid,),
        )
        conn.execute(
            "UPDATE strategy_events SET details_json=json_set(details_json,?,?) "
            "WHERE from_state=to_state AND strategy_id=?", (f"$.{path}", value, sid),
        )
    check = execution_check(sid)
    assert not check["executable"] and check["kind"] == "unverified"
    assert check["accepted"]["verified"] is False


def _open_exposure(sid: str, kind: str) -> None:
    with get_db() as conn:
        if kind == "reservation":
            conn.execute(
                "INSERT INTO portfolio_positions(trade_id,asset,direction,strategy,risk_pct,execution_type) "
                "VALUES ('position','ETH','long',?,0.1,'live')", (sid,),
            )
            return
        signal = {"pending_open_reconcile": True} if kind == "pending" else {}
        if kind == "exchange_order":
            signal["entry_exchange_client_order_id"] = "test-order"
        conn.execute(
            "INSERT INTO trades(id,strategy,asset,direction,execution_type,status,signal_data) "
            "VALUES ('position',?,'ETH','long',?,?,?)",
            (sid, "paper" if kind == "exchange_order" else "live",
             "UNKNOWN" if kind == "unknown" else "OPEN", json.dumps(signal)),
        )


@pytest.mark.parametrize("kind", ["open", "pending", "unknown", "reservation", "exchange_order"])
def test_changed_controls_wait_for_a_flat_reconciled_live_book(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    from forven.strategies import execution_check as checks
    from tests.test_execution_check import _accepted_live, _edit_params

    row, _ = _accepted_live()
    sid = row["id"]
    _edit_params(sid, execution_profile={"stop_loss_pct": 0.01})
    reviewed = checks.execution_check(sid)
    assert reviewed["actions"]["restore"] and reviewed["restore_review_id"]
    _open_exposure(sid, kind)
    blocked = checks.execution_check(sid)
    assert not blocked["actions"]["restore"] and "reconcile" in blocked["restore_block"]
    with pytest.raises(ValueError, match="reconcile"):
        checks.restore_validated_params(sid, reason="Undo edit", review_id=reviewed["restore_review_id"])
    with get_db() as conn:
        saved = conn.execute("SELECT params FROM strategies WHERE id=?", (sid,)).fetchone()[0]
        assert json.loads(saved)["execution_profile"]["stop_loss_pct"] == 0.01
        assert conn.execute("SELECT COUNT(*) FROM strategy_events WHERE from_state=to_state").fetchone()[0] == 1
        conn.execute("UPDATE strategies SET params=? WHERE id=?", (json.dumps({"rsi_period": 14}), sid))

    # A change only to signal defaults cannot touch an existing live order.
    monkeypatch.setattr(checks, "_apply_restored_execution_profile", lambda *a, **k: pytest.fail("modified live order"))
    same = checks.execution_check(sid)
    assert same["actions"]["restore"] and same["restore_block"] is None
    after = checks.restore_validated_params(sid, reason="Undo signal edit", review_id=same["restore_review_id"])
    assert after["executable"] and after["open_position_update"] is None


@pytest.mark.parametrize("race", ["strategy", "account", "stage", "order", "sanity"])
def test_restore_rechecks_current_inputs_and_never_reports_an_unsaved_change(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, race: str,
) -> None:
    from forven.api_domains import trading
    from forven.strategies.execution_check import execution_check, restore_validated_params
    from tests.test_execution_check import _accepted_live, _edit_params

    row, _ = _accepted_live()
    sid = row["id"]
    saved = _edit_params(sid, rsi_period=21, execution_profile={"stop_loss_pct": 0.02})
    review = execution_check(sid)["restore_review_id"]
    original = brain.update_strategy_params

    def concurrent_change(*args: object, **kwargs: object) -> dict | None:
        if race == "account":
            monkeypatch.setattr(trading, "current_account_scope", lambda: "changed")
        elif race == "strategy":
            saved.update(_edit_params(sid, rsi_period=29))
        elif race == "stage":
            with get_db() as conn:
                conn.execute("UPDATE strategies SET stage='archived' WHERE id=?", (sid,))
        elif race == "order":
            _open_exposure(sid, "pending")
        else:
            monkeypatch.setattr(brain, "_check_param_sanity", lambda params: (False, "fixture"))
        return original(*args, **kwargs)

    monkeypatch.setattr(brain, "update_strategy_params", concurrent_change)
    with pytest.raises(ValueError, match="Refresh|reconcile|safety checks"):
        restore_validated_params(sid, reason="Restore defaults", review_id=review)
    with get_db() as conn:
        assert json.loads(conn.execute("SELECT params FROM strategies WHERE id=?", (sid,)).fetchone()[0]) == saved
        assert conn.execute("SELECT COUNT(*) FROM strategy_events WHERE from_state=to_state").fetchone()[0] == 1


def test_post_commit_paper_restore_cannot_change_live_orders(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven import scanner
    from forven.api_domains import paper_control
    from forven.strategies.execution_check import _apply_restored_execution_profile

    positions = [
        {"id": "local", "execution_type": "paper", "status": "OPEN"},
        {"id": "live", "execution_type": "live", "status": "OPEN"},
        {"id": "pending", "execution_type": None, "status": "OPEN"},
        {"id": "legacy", "execution_type": "paper", "status": "OPEN", "signal_data": {"entry_exchange_order_id": "old"}},
    ]
    monkeypatch.setattr(scanner, "_get_open_trades", lambda sid: positions)
    monkeypatch.setattr(paper_control, "_strategy_timeframe", lambda sid: "1h")
    monkeypatch.setattr(paper_control, "_profile_levels_for_trade", lambda *args: {})
    seen = []
    monkeypatch.setattr(paper_control, "_apply_levels_to_open_trade", lambda trade, levels: seen.append(trade["id"]))
    _apply_restored_execution_profile("fixture", {}, {"execution_profile": {"stop_loss_pct": 0.02}}, actor="ui")
    assert seen == ["local"]


def test_manual_current_engine_backtest_is_reviewable_without_auto_acceptance(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven import api_core
    from forven.strategies import backtest, registry
    from forven.strategies.execution_check import accept_backtest, execution_check
    from tests.test_execution_check import _edit_params
    from tests.test_scanner_kernel_paper_integration import _frame

    sid, original = _engine_hold()
    _edit_params(sid, rsi_period=14, rsi_entry=45, rsi_exit=55, ema_fast=10, ema_slow=30, adx_min=0,
                 execution_profile={"sizing_mode": "fixed", "fixed_size": 500, "stop_loss_pct": 5})
    run = backtest.backtest_strategy
    monkeypatch.setattr(registry, "discover", lambda *args, **kwargs: None)
    monkeypatch.setattr(backtest, "_should_use_process_isolation", lambda: False)
    candles = _frame(1000)
    monkeypatch.setattr(backtest, "backtest_strategy", lambda **kwargs: run(candles_df=candles.copy(), **kwargs))
    monkeypatch.setattr(api_core, "_write_backtest_result_artifacts", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_core, "_build_backtest_chart_context_payload", lambda **kwargs: None)
    monkeypatch.setattr("forven.quant_skills_extractor.record_backtest_for_learning", lambda **kwargs: None)
    body = api_core.BacktestSubmitBody(
        strategy_id=sid, preserve_result=True, fee_bps=0, slippage_bps=0, initial_capital=25000,
    )
    incomplete = api_core.post_backtest_submit(body)
    blocked = execution_check(sid)
    assert not blocked["executable"] and not blocked["candidates"] and not blocked["actions"]["accept_backtest"]
    assert "funding history" in blocked["candidate_block"]
    with pytest.raises(ValueError, match="funding history"):
        accept_backtest(sid, incomplete["result_id"], reason="Review incomplete report")
    assert execution_check(sid)["accepted"]["result_id"] == original

    # A deterministic rate at each point in time is available to the kernel.
    # No missing bars, future values or hand-built evidence flags.
    candles["funding_rate"] = 0.00001
    result = api_core.post_backtest_submit(body)
    review = execution_check(sid)
    assert not review["executable"] and review["kind"] == "engine_changed"
    assert review["accepted"]["result_id"] == original
    assert [c["result_id"] for c in review["candidates"]] == [result["result_id"]]
    candidate = review["candidates"][0]
    assert candidate["trades"] > 0
    assert candidate["fee_bps"] == candidate["slippage_bps"] == 0
    assert candidate["initial_capital"] == 25000
    assert candidate["funding_complete"] is True and candidate["funding_coverage_pct"] == 100
    assert review["candidate_block"] is None
    assert candidate["scored_window"] == "split"
    assert candidate["start_date"] == candles.index[0].isoformat()
    assert candidate["evaluation_start"] == candles.index[700].isoformat()
    assert candidate["evaluation_end"] == candidate["end_date"] == candles.index[-1].isoformat()
    with get_db() as conn:
        metrics = json.loads(conn.execute("SELECT metrics_json FROM backtest_results WHERE result_id=?",
                                          (candidate["result_id"],)).fetchone()[0])
    held_out = metrics["out_of_sample"]
    assert held_out["funding_applied"] and candidate["trades"] == held_out["total_trades"]
    for key in ("total_return_pct", "max_drawdown_pct", "win_rate"):
        assert candidate[key] == held_out[key]
    assert candidate["win_rate"] == pytest.approx(held_out["wins"] / candidate["trades"])
    after = accept_backtest(sid, candidate["result_id"], reason="Reviewed current engine", review_id=candidate["review_id"])
    assert after["executable"] and after["accepted"]["result_id"] == candidate["result_id"]
    # A later cleanup of the report cannot rewrite the accepted snapshot.
    with get_db() as conn:
        conn.execute("UPDATE backtest_results SET metrics_json='{}',deleted_at=datetime('now') WHERE result_id=?",
                     (candidate["result_id"],))
    assert execution_check(sid)["accepted"] == after["accepted"]
    assert execution_check(sid)["executable"]


@pytest.mark.parametrize("proof", [
    {},
    {"funding_applied": False, "funding_complete": True},
    {"funding_applied": True, "funding_complete": "false"},
    {"funding_applied": True, "funding_complete": False},
    {"funding_applied": True, "funding_complete": True, "out_of_sample": {"funding_complete": False}},
])
def test_new_funded_baseline_requires_measured_funding(
    forven_db: object, proof: dict[str, object],
) -> None:
    from forven.strategies.execution_check import accept_backtest, execution_check

    row, result_id = _live_baseline_fixture()
    with get_db() as conn:
        conn.execute(
            "UPDATE backtest_results SET config_json=json_set(config_json,'$.execution_contract.include_funding',"
            "json('true')),metrics_json=? WHERE result_id=?", (json.dumps({"total_trades": 5, **proof}), result_id),
        )
    review = execution_check(row["id"])
    assert "funding history" in review["candidate_block"]
    assert not review["candidates"] and not review["executable"]
    with pytest.raises(ValueError, match="funding history"):
        accept_backtest(row["id"], result_id, reason="Review")
    assert not execution_check(row["id"])["executable"]
