"""A single validation run must own every measured value considered by the gate."""
from __future__ import annotations

import json
import threading

import pytest

from forven import db, evolution, policy
from forven.backtest_publication import matrix_run_metrics, strategy_snapshot
from forven.control_plane.approvals import create_approval
from forven.gauntlet.store import create_or_get_workflow
from forven.strategies.backtest import _sync_strategy_metrics_and_promote_if_eligible
from tests.test_pipeline_hardening import _committed_matrix, _insert_strategy
from tests.test_quick_screen_fair_sample import _slice

_SID = "S-MATRIX"
_RUN = "BT-MATRIX"


def _candidate() -> dict:
    with db.get_db() as conn:
        return dict(conn.execute("SELECT * FROM strategies WHERE id=?", (_SID,)).fetchone())


def _split(trades: int, ratio: float) -> dict:
    training = _slice(trades=trades, sharpe=1.0)
    held_back = _slice(trades=trades, sharpe=ratio)
    return {
        **held_back, "scored_window": "split", "in_sample": training,
        "out_of_sample": held_back, "robustness": ratio,
    }


def _record(metrics: dict, symbol: str, timeframe: str) -> dict:
    config = {"strategy_snapshot": strategy_snapshot(_candidate()), "sync_strategy_state": True, "job_id": "test"}
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id,strategy_id,result_type,symbol,timeframe,metrics_json,config_json,created_at)
               VALUES (?,?,'backtest',?,?,?,?,datetime('now'))""",
            (_RUN, _SID, symbol, timeframe, json.dumps(metrics), json.dumps(config)),
        )
    return {"run_id": _RUN, "metrics": metrics}


@pytest.mark.parametrize("origin", ["matrix", "submission"])
@pytest.mark.parametrize("rule", ["fair_sample", "strict"])
@pytest.mark.parametrize(("old", "current", "expected"), [(95, 0.70, "quick_screen"), (10, 0.90, "gauntlet")])
def test_new_screen_uses_its_own_observations(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, origin: str, rule: str,
    old: int, current: float, expected: str,
) -> None:
    policy.save_pipeline_config({
        "pipeline_preset": "custom", "quick_screen": {"rule": rule, "min_robustness_score": 80},
    })
    prior = {
        **_split(3, 0.5), "robustness_score": old, "composite_robustness_score": old,
        "robustness_tests_passed": 4 if old > 50 else 0, "robustness_tests_total": 5,
        "archetype_fingerprint": "original-family",
    }
    _insert_strategy(_SID, stage="quick_screen", owner="simulation-agent", metrics=prior)
    fresh = _split(75, current)
    if origin == "matrix":
        monkeypatch.setattr(evolution, "_build_validation_contexts", lambda *a, **kw: [("ETH/USDT", "1h")])
        monkeypatch.setattr(
            evolution, "_run_backtest_validation_sync",
            lambda **kw: _record(fresh, kw["symbol"], kw["timeframe"]),
        )
        outcome = evolution.run_testing_step()
        assert outcome["validated"] and outcome["promoted"] == (expected == "gauntlet")
    else:
        _record(fresh, "ETH", "1m")
        _sync_strategy_metrics_and_promote_if_eligible(
            _SID, None, promotion_reason="fresh screen", result_id=_RUN, job_id="test",
        )

    row = _candidate()
    stored = json.loads(row["metrics"])
    assert row["stage"] == expected
    assert policy.measured_robustness_points(stored) == pytest.approx(current * 100)
    assert stored["archetype_fingerprint"] == "original-family"
    assert set(stored).isdisjoint({
        "composite_robustness_score", "robustness_score", "robustness_tests_passed", "robustness_tests_total",
    })
    with db.get_db() as conn:
        codes = [item[0] for item in conn.execute("SELECT reason_code FROM gate_rejections WHERE strategy_id=?", (_SID,))]
        recorded = conn.execute("SELECT metrics_json FROM backtest_results WHERE result_id=?", (_RUN,)).fetchone()
    assert ("robustness_reject" in codes) == (expected == "quick_screen")
    assert json.loads(recorded[0]) == fresh


@pytest.mark.parametrize("change", ["paper", "params", "metrics", "archived", "approval", "workflow", "trashed"])
def test_slow_validation_cannot_overwrite_a_newer_decision(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    _insert_strategy(_SID, stage="quick_screen", owner="simulation-agent", metrics={})
    newer = {}

    def finish_late(**kwargs: object) -> dict:
        metrics = _split(75, 0.9)
        _record(metrics, "BTC/USDT", "4h")
        with db.get_db() as conn:
            if change in {"paper", "archived"}:
                conn.execute("UPDATE strategies SET stage=?, status=? WHERE id=?", (change, change, _SID))
            elif change == "params":
                conn.execute("UPDATE strategies SET params=? WHERE id=?", (json.dumps({"period": 51}), _SID))
            elif change == "trashed":
                conn.execute("UPDATE backtest_results SET deleted_at=datetime('now') WHERE result_id=?", (_RUN,))
            elif change == "workflow":
                create_or_get_workflow(strategy_id=_SID)
            elif change == "approval":
                create_approval(approval_type="promotion", target_id=_SID, conn=conn)
            else:
                conn.execute("UPDATE strategies SET metrics=? WHERE id=?", (json.dumps({"total_trades": 17}), _SID))
        newer.update(_candidate())
        return {"best": {"symbol": "BTC/USDT", "timeframe": "4h", "metrics": metrics, "fitness": 1.0, "run_id": _RUN}}

    monkeypatch.setattr(evolution, "_run_backtest_validation_matrix_sync", finish_late)
    outcome = evolution.run_testing_step()
    assert newer and _candidate() == newer
    assert not outcome["promoted"] and not outcome["archived"] and not outcome["validated"]
    assert outcome["validation_superseded_ids"] == [_SID]
    with db.get_db() as conn:
        assert not conn.execute(
            "SELECT 1 FROM strategy_events WHERE strategy_id=? AND reason LIKE 'Gate failure:%'", (_SID,),
        ).fetchone()


@pytest.mark.parametrize(("selected", "saved", "valid"), [
    ("ETH/USDT", "ethusdt", True),
    ("eth/usdt:usdt", "ETH", True),
    ("ETH/USDT", "ETH/USDC", False),
    ("GENERIC", "GENERIC", False),
    ("1h", "1h", False),
])
def test_matrix_requires_two_valid_matching_markets(
    forven_db: object, selected: str, saved: str, valid: bool,
) -> None:
    _insert_strategy(_SID, stage="quick_screen", owner="simulation-agent", metrics={})
    metrics = _split(76, 0.9)
    _record(metrics, saved, "1h")
    with db.get_db() as conn:
        observed = matrix_run_metrics(conn, _SID, _RUN, selected, "1h")
    assert observed == (metrics if valid else None)


@pytest.mark.parametrize("missing", ["run_id", "persist_failed", "empty", "trashed", "wrong_market", "pending", "example"])
def test_incomplete_or_removed_result_cannot_win_validation(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, missing: str,
) -> None:
    _insert_strategy(_SID, stage="quick_screen", owner="simulation-agent", metrics={})
    fresh = _split(76, 0.9)
    result = _record(fresh, "ETH/USDT", "1h")
    if missing == "run_id":
        result["run_id"] = None
    elif missing == "persist_failed":
        result["persist_failed"] = True
    elif missing == "empty":
        result["metrics"] = {}
    elif missing == "wrong_market":
        with db.get_db() as conn:
            conn.execute("UPDATE backtest_results SET symbol='SOL/USDT' WHERE result_id=?", (_RUN,))
    elif missing in {"pending", "example"}:
        config = {"status": "running"} if missing == "pending" else {"offline_example": True}
        with db.get_db() as conn:
            conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id=?", (json.dumps(config), _RUN))
    else:
        with db.get_db() as conn:
            conn.execute("UPDATE backtest_results SET deleted_at=datetime('now') WHERE result_id=?", (_RUN,))
    monkeypatch.setattr(evolution, "_build_validation_contexts", lambda *a, **kw: [("ETH/USDT", "1h")])
    monkeypatch.setattr(evolution, "_run_backtest_validation_sync", lambda **kw: result)
    screen = evolution._run_backtest_validation_matrix_sync(_SID, "rsi_momentum", "ETH/USDT", "1h", {})
    assert screen["best"] is None
    assert screen["contexts"][0]["error"] == "validation_result_unavailable"
    assert json.loads(_candidate()["metrics"]) == {}


def test_equal_scores_keep_the_declared_preference_even_if_the_second_context_finishes_first(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _insert_strategy(_SID, stage="quick_screen", owner="simulation-agent", metrics={})
    contexts = [("ETH/USDT", "1h"), ("BTC/USDT", "1h")]
    second_scored = threading.Event()
    metrics = _split(76, 0.9)

    def reordered(symbol: str, timeframe: str, **kwargs: object) -> dict:
        if symbol == contexts[0][0]:
            assert second_scored.wait(timeout=5)
        entry = _committed_matrix(_SID, {"best": {"symbol": symbol, "timeframe": timeframe, "metrics": metrics}})
        return entry["best"]

    def score(observed: dict) -> float:
        second_scored.set()
        return 1.0

    monkeypatch.setattr(evolution, "_build_validation_contexts", lambda *a, **kw: contexts)
    monkeypatch.setattr(evolution, "_backtest_matrix_workers", lambda: 2)
    monkeypatch.setattr(evolution, "_run_backtest_validation_sync", reordered)
    monkeypatch.setattr(evolution, "score_strategy", score)
    result = evolution._run_backtest_validation_matrix_sync(_SID, "rsi_momentum", "ETH/USDT", "1h", {})
    assert result["best"]["symbol"] == "ETH/USDT"
    assert [(item["symbol"], item["timeframe"]) for item in result["contexts"]] == contexts
    assert all(item["error"] is None for item in result["contexts"])
