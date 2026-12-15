"""Operator defaults and their evidence pin must commit together or not at all."""

from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from forven import api_core as core
from forven import brain, db

pytestmark = pytest.mark.usefixtures("forven_db")
ORIGINAL = {"bb_period": 20, "bb_std": 2.0}


def _prepare(
    *, result_type: str = "backtest", config: dict | None = None, metrics: dict | None = None,
    stage: str = "quick_screen",
) -> None:
    with db.get_db() as conn:
        conn.execute(
            """INSERT INTO strategies (id, name, type, symbol, timeframe, params, status, stage)
               VALUES ('PIN', 'Pin candidate', 'bollinger', 'BTC/USDT', '1h', ?, ?, ?)""",
            (json.dumps(ORIGINAL), stage, stage),
        )
        conn.execute(
            """INSERT INTO backtest_results (result_id, strategy_id, result_type, symbol, timeframe,
                                            config_json, metrics_json)
               VALUES ('run', 'PIN', ?, 'ETH/USDT', '4h', ?, ?)""",
            (result_type, json.dumps(config or {}), json.dumps(metrics or {})),
        )


def _read() -> tuple:
    with db.get_db() as conn:
        data = conn.execute("SELECT params, pinned_backtest_id, symbol, timeframe FROM strategies WHERE id='PIN'").fetchone()
    return (json.loads(data["params"]), data["pinned_backtest_id"], data["symbol"], data["timeframe"])


def _save(actor: str = "ui") -> dict:
    return core.update_strategy_default_params("PIN", {"bb_period": 25}, pinned_backtest_id="run", actor=actor)


@pytest.mark.parametrize(("kind", "config", "metrics"), [
    ("example", {}, {}),
    ("backtest", {"offline_example": True}, {}),
    ("backtest", {"what_if": True}, {}),
    ("holdout", {"status": "succeeded"}, {"verdict": "PASS"}),
    ("holdout", {"status": "purged", "holdout_spent": True}, {}),
    ("optimization", {"status": "succeeded"}, {}),
    ("backtest", {"status": "purged"}, {}),
    ("backtest", {"status": "unexpected"}, {}),
    ("backtest", {"status": "succeeded"}, {"status": "failed"}),
    ("backtest", {"status": "running"}, {"status": "succeeded"}),
    ("backtest", {"error": "Insufficient coverage"}, {}),
    ("backtest", {}, {"error": "No candles"}),
])
def test_ineligible_evidence_cannot_rehome_a_strategy_or_change_defaults(
    kind: str, config: dict, metrics: dict,
) -> None:
    _prepare(result_type=kind, config=config, metrics=metrics)
    with pytest.raises(HTTPException) as caught:
        _save()
    assert caught.value.status_code == 422 and "pin" in str(caught.value.detail).lower()
    assert _read() == (ORIGINAL, None, "BTC/USDT", "1h")


@pytest.mark.parametrize("status", ["success", "succeeded", "completed", ""])
def test_explicit_valid_pin_restores_both_soft_delete_markers_and_syncs_fields(status: str) -> None:
    _prepare(config={"status": status})
    core.trash_backtest_result("run")
    assert core.get_backtest_trash()
    assert _save()["pinned_backtest_id"] == "run"
    params, *current = _read()
    assert params["bb_period"] == 25 and current == ["run", "ETH/USDT", "4h"]
    assert not core.get_backtest_trash()
    with db.get_db() as conn:
        assert conn.execute("SELECT deleted_at FROM backtest_results WHERE result_id='run'").fetchone()[0] is None


@pytest.mark.parametrize("change", ["purge", "asset_freeze", "example", "missing"])
def test_race_between_read_and_pin_never_partially_saves(
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    _prepare()
    original = brain.update_strategy_params

    def concurrent_change(*args: object, **kwargs: object) -> dict | None:
        if change == "purge":
            core.trash_backtest_result("run")
            core.permanent_delete_backtest_result("run")
        else:
            with db.get_db() as conn:
                if change == "asset_freeze":
                    conn.execute("UPDATE strategies SET stage='paper', status='paper' WHERE id='PIN'")
                elif change == "example":
                    conn.execute("UPDATE backtest_results SET config_json=? WHERE result_id='run'", ('{"what_if":true}',))
                else:
                    conn.execute("DELETE FROM backtest_results WHERE result_id='run'")
        return original(*args, **kwargs)

    monkeypatch.setattr(brain, "update_strategy_params", concurrent_change)
    with pytest.raises(HTTPException) as caught:
        _save()
    assert caught.value.status_code in {409, 422}
    assert _read() == (ORIGINAL, None, "BTC/USDT", "1h")
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM strategy_events WHERE strategy_id='PIN'").fetchone()


def test_failed_restore_rolls_back_params_pin_and_market() -> None:
    _prepare()
    core.trash_backtest_result("run")
    with db.get_db() as conn:
        conn.execute(
            """CREATE TRIGGER refuse_restore BEFORE DELETE ON backtest_result_trash
               BEGIN SELECT RAISE(ABORT, 'disposable write failure'); END"""
        )
    with pytest.raises(HTTPException) as caught:
        _save()
    assert caught.value.status_code == 409
    assert _read() == (ORIGINAL, None, "BTC/USDT", "1h")
    with db.get_db() as conn:
        assert conn.execute("SELECT deleted_at FROM backtest_results WHERE result_id='run'").fetchone()[0]
        assert conn.execute("SELECT 1 FROM backtest_result_trash WHERE result_id='run'").fetchone()


def test_automated_actor_cannot_set_a_pin_when_defaults_are_locked() -> None:
    _prepare(stage="paper")
    with db.get_db() as conn:
        conn.execute("UPDATE backtest_results SET symbol='BTC/USDT'")
    with pytest.raises(HTTPException) as caught:
        _save(actor="system")
    assert caught.value.status_code == 409
    assert _read() == (ORIGINAL, None, "BTC/USDT", "1h")


def test_sanity_rejection_leaves_defaults_and_audit_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare()
    monkeypatch.setattr(brain, "_check_param_sanity", lambda params: (False, "impossible parameter range"))
    with pytest.raises(HTTPException) as rejected:
        _save()
    assert rejected.value.status_code == 422
    assert "impossible parameter range" in str(rejected.value.detail)
    assert _read() == (ORIGINAL, None, "BTC/USDT", "1h")
    with db.get_db() as conn:
        assert not conn.execute("SELECT 1 FROM strategy_events WHERE strategy_id='PIN'").fetchone()
