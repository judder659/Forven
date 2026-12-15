"""The final Gauntlet slot belongs to one strategy even under parallel intake."""

from concurrent.futures import ThreadPoolExecutor
import json
import threading

import pytest

from forven import brain
from forven.db import get_db, kv_set
from forven.gauntlet import engine
from tests.test_quick_screen_fair_sample import _insert_strategy, _slice


def _eligible(sid: str) -> None:
    metrics = _slice(trades=44, sharpe=1.3)
    _insert_strategy(sid, metrics)
    with get_db() as conn:
        conn.execute(
            """INSERT INTO backtest_results
               (result_id,strategy_id,result_type,symbol,timeframe,metrics_json,config_json,created_at)
               VALUES (?,?,'backtest','BTC','1h',?,'{}',datetime('now'))""",
            (f"result-{sid}", sid, json.dumps(metrics)),
        )


def test_concurrent_promotions_cannot_both_claim_the_last_gauntlet_slot(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    kv_set("pipeline:wip_cap:gauntlet", 1)
    candidates = ["S-FIRST", "S-SECOND"]
    for sid in candidates:
        _eligible(sid)
    evaluated = threading.Barrier(2)
    original = brain.evaluate_promotion

    def simultaneous(*args: object, **kwargs: object) -> tuple[bool, str]:
        result = original(*args, **kwargs)
        assert result[0], result[1]
        evaluated.wait(timeout=10)
        return result

    def promote(sid: str) -> dict:
        return brain.transition_stage(sid, "gauntlet", actor="gauntlet_workflow")

    monkeypatch.setattr(brain, "evaluate_promotion", simultaneous)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(promote, candidates))
    assert sorted(row["to"] for row in results) == ["gauntlet", "quick_screen"]
    blocked, = (row for row in results if row["to"] == "quick_screen")
    assert blocked["reason_code"] == "wip_cap_exceeded"
    assert "1/1" in blocked["blocked_reason"]
    assert blocked["reason_code"] in engine.RETRYABLE_BLOCK_REASON_CODES
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM strategies WHERE stage='gauntlet'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM gate_rejections").fetchone()[0] == 0
        assert conn.execute(
            """SELECT COUNT(*) FROM strategy_events WHERE strategy_id=? AND to_state='quick_screen'
               AND json_extract(details_json,'$.motion')='wip_cap_exceeded'""",
            (blocked["strategy_id"],),
        ).fetchone()[0] == 1
    monkeypatch.setattr(brain, "evaluate_promotion", original)
    # A capacity wait may proceed normally once there is room.
    kv_set("pipeline:wip_cap:gauntlet", 2)
    assert promote(blocked["strategy_id"])["to"] == "gauntlet"


def test_a_cap_change_during_validation_takes_effect_before_admission(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    kv_set("pipeline:wip_cap:gauntlet", 2)
    _eligible("S-INCUMBENT")
    _eligible("S-CHALLENGER")
    assert brain.transition_stage("S-INCUMBENT", "gauntlet")["to"] == "gauntlet"
    original = brain.evaluate_promotion

    def lower_limit(*args: object, **kwargs: object) -> tuple[bool, str]:
        result = original(*args, **kwargs)
        assert result[0], result[1]
        kv_set("pipeline:wip_cap:gauntlet", 1)
        return result

    monkeypatch.setattr(brain, "evaluate_promotion", lower_limit)
    held = brain.transition_stage("S-CHALLENGER", "gauntlet")
    assert held["to"] == "quick_screen" and held["reason_code"] == "wip_cap_exceeded"
    assert "1/1" in held["blocked_reason"]


def test_unreadable_wip_settings_do_not_open_a_default_capacity(forven_db: object) -> None:
    _eligible("S-CHALLENGER")
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO kv(key,value) VALUES ('pipeline:wip_cap:gauntlet','{invalid')")
    held = brain.transition_stage("S-CHALLENGER", "gauntlet")
    assert held["to"] == "quick_screen" and held["reason_code"] == "wip_cap_exceeded"
    assert "capacity gate unavailable" in held["blocked_reason"]
