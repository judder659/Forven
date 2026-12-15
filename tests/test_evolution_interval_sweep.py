"""Ordinary and operator sweeps use the same market coverage as the actual paper gate."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from forven import api_core, db, evolution, policy
from forven.engine_provenance import BACKTEST_ENGINE_VERSION
from forven.routers import lifecycle
from tests.test_gauntlet_queue_integrity import _strategy
from tests.test_timeframe_coverage import _run


def _sweep(sid: str, caller: str) -> dict:
    if caller == "operator":
        return lifecycle.run_timeframe_sweep(sid)
    return evolution._execute_gauntlet_step("run_timeframe_sweep", sid, "rsi_momentum", "ETH/USDT", "1h", {})


def _prepare(monkeypatch: pytest.MonkeyPatch, intervals: object) -> tuple[str, list[str]]:
    sid = _strategy()
    db.kv_set("forven:pipeline:settings", {"gate_sweep_timeframes": intervals})
    calls: list[str] = []

    def accepted(body: api_core.BacktestSubmitBody, *, skip_auto_trash: bool) -> dict:
        assert body.strategy_id == sid and body.symbol == "ETH/USDT" and skip_auto_trash
        assert body.params == {}
        calls.append(body.timeframe)
        return {"result_id": "measured", "status": "succeeded"}

    monkeypatch.setattr(api_core, "post_backtest_submit", accepted)
    return sid, calls


@pytest.mark.parametrize("caller", ["operator", "evolution"])
def test_sweep_does_not_restore_operator_trash_or_reuse_draft_results(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, caller: str,
) -> None:
    sid, calls = _prepare(monkeypatch, ["1h", "4h", "1d", "15m", "5m"])
    ordinary = _run(sid, "1h")
    hidden = _run(sid, "4h")
    tombstone = _run(sid, "1d")
    _run(sid, "15m", what_if=True)
    _run(sid, "5m", offline_example=True)
    with db.get_db() as conn:
        conn.execute("UPDATE backtest_results SET deleted_at=datetime('now') WHERE result_id=?", (hidden,))
        conn.execute("INSERT INTO backtest_result_trash VALUES (?, datetime('now'))", (tombstone,))
        before = [tuple(row) for row in conn.execute("SELECT * FROM backtest_results ORDER BY result_id")]
    result = _sweep(sid, caller)
    assert calls == result["submitted"] == ["4h", "1d", "15m", "5m"]
    assert result["skipped"] == ["1h"] and result["total_timeframes"] == 5
    if caller == "operator":
        assert result["ok"] is True and result["strategy_id"] == sid
    else:
        assert result["recovered"] == 0
    with db.get_db() as conn:
        assert [tuple(row) for row in conn.execute("SELECT * FROM backtest_results ORDER BY result_id")] == before
        assert conn.execute("SELECT result_id FROM backtest_result_trash").fetchone()[0] == tombstone
        assert conn.execute("SELECT deleted_at FROM backtest_results WHERE result_id=?", (ordinary,)).fetchone()[0] is None
    assert policy._check_multi_tf_backtests(sid, 3)[2] == ["1h"]


@pytest.mark.parametrize("caller", ["operator", "evolution"])
def test_sweep_skips_only_measured_or_fresh_inflight_requests(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, caller: str,
) -> None:
    sid, calls = _prepare(monkeypatch, "1h,4h,1d,15m,5m,1H, 1m ")
    _run(sid, "1h", status="running")
    _run(sid, "4h", status="failed")
    _run(sid, "1d", params={"period": 5})
    _run(sid, "15m", engine_version=BACKTEST_ENGINE_VERSION - 1)
    stuck = _run(sid, "5m", metrics={"status": "queued"})
    wrong = _run(sid, "1m")
    with db.get_db() as conn:
        conn.execute("UPDATE backtest_results SET symbol='XRP/USDT' WHERE result_id=?", (wrong,))
        conn.execute("UPDATE backtest_results SET created_at=? WHERE result_id=?",
                     ((datetime.now(timezone.utc) - timedelta(days=7)).isoformat(), stuck))
    result = _sweep(sid, caller)
    assert result["pending"] == ["1h"] and result["skipped"] == ["1h"]
    assert result["total_timeframes"] == 6
    assert calls == result["submitted"] == ["4h", "1d", "15m", "5m", "1m"]
    assert policy._check_multi_tf_backtests(sid, 3)[2] == []


def test_sweep_uses_verified_interval_evidence_without_a_second_baseline(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from forven.backtest_publication import strategy_snapshot

    sid, calls = _prepare(monkeypatch, ["1h", "4h"])
    with db.get_db() as conn:
        current = dict(conn.execute("SELECT * FROM strategies WHERE id=?", (sid,)).fetchone())
    _run(sid, "1h")
    _run(sid, "4h", kind="timeframe_coverage", coverage_snapshot=strategy_snapshot(current))
    result = _sweep(sid, "operator")
    assert not calls and not result["submitted"]
    assert result["skipped"] == ["1h", "4h"] and not result["pending"]
    assert policy._check_multi_tf_backtests(sid, 2)[0]


def test_sweep_reports_failures_without_private_exception_text_or_false_success(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid, _ = _prepare(monkeypatch, ["1h", "4h", "unsupported"])

    def failed(body: api_core.BacktestSubmitBody, **kwargs: object) -> dict:
        if body.timeframe == "1h":
            raise RuntimeError("sensitive/path")
        return {"status": "failed", "error": "sensitive/path"}

    monkeypatch.setattr(api_core, "post_backtest_submit", failed)
    result = _sweep(sid, "operator")
    assert result["submitted"] == [] and len(result["errors"]) == 3
    assert "sensitive/path" not in json.dumps(result)
    assert all("check" in issue["error"].lower() or "settings" in issue["error"].lower() for issue in result["errors"])
    assert _sweep("missing", "operator") == {"ok": False, "error": "Strategy not found"}


def test_operator_sweep_route_only_forwards_the_strategy_to_the_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = {"ok": True, "strategy_id": "S-NO-DATABASE", "submitted": ["1h"]}
    monkeypatch.setattr(evolution, "run_missing_timeframe_sweep", lambda strategy_id: {**expected, "strategy_id": strategy_id})
    assert lifecycle.run_timeframe_sweep("S-NO-DATABASE") == expected


def test_overlapping_sweeps_do_not_repeat_the_same_backtest_and_release_after_failure(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid, _ = _prepare(monkeypatch, ["1h"])
    overlaps: list[dict] = []

    def check_other_path(*args: object, **kwargs: object) -> None:
        overlaps.append(_sweep(sid, "evolution"))
        raise RuntimeError("failed after dispatch")

    monkeypatch.setattr(api_core, "post_backtest_submit", check_other_path)
    for _ in range(2):
        result = _sweep(sid, "operator")
        assert result["errors"] and not result["submitted"]
    assert len(overlaps) == 2
    assert all(not overlap["ok"] and "already running" in overlap["detail"] for overlap in overlaps)


@pytest.mark.parametrize("raw_params", ["[2]", "invalid"])
def test_sweep_does_not_silently_replace_corrupt_strategy_inputs_with_defaults(
    forven_db: object, monkeypatch: pytest.MonkeyPatch, raw_params: str,
) -> None:
    sid, calls = _prepare(monkeypatch, ["1h"])
    with db.get_db() as conn:
        conn.execute("UPDATE strategies SET params=? WHERE id=?", (raw_params, sid))
    result = _sweep(sid, "operator")
    assert result["ok"] is False and "parameters" in result["error"]
    assert calls == []
