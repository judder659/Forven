"""Result links must keep the canonical measurements and data warnings."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from forven import backtest_api, db


@pytest.fixture()
def result_strategy(forven_db: Path) -> str:
    with db.get_db() as conn:
        sid, _, _ = db.create_strategy_container(
            conn=conn, name="replay", type_="adl", symbol="BTC/USDT", timeframe="1h", params={},
        )
    return sid


def _insert(sid: str, result_id: str, result_type: str, config_json: str, metrics_json: str) -> None:
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO backtest_results(result_id, strategy_id, result_type, symbol, timeframe, "
            "start_date, end_date, metrics_json, config_json) "
            "VALUES(?, ?, ?, 'BTC', '1h', '2026-01-22', '2026-04-22', ?, ?)",
            (result_id, sid, result_type, metrics_json, config_json),
        )


@pytest.mark.parametrize("kind", ["backtest", "example"])
def test_job_link_returns_the_same_sqlite_detail_as_the_result_link(result_strategy: str, kind: str) -> None:
    job_id, result_id = "bt_777a77", "adl-manual-777"
    config = {"job_id": job_id, "offline_example": kind == "example", "warnings": ["Funding is incomplete."]}
    metrics = {
        "in_sample": {"total_trades": 12}, "out_of_sample": {"total_trades": 9},
        "funding_applied": True, "funding_complete": False, "funding_coverage_pct": 0.0,
        "total_trades": 9, "total_return_pct": -0.017,
    }
    _insert(result_strategy, result_id, kind, json.dumps(config), json.dumps(metrics))
    _insert(result_strategy, "unrelated", "backtest", "{", "{}")
    canonical = backtest_api._build_sqlite_backtest_detail(result_id)
    by_job = backtest_api._build_sqlite_backtest_detail(job_id)
    assert by_job == canonical
    assert by_job is not None
    assert by_job["id"] == by_job["result_id"] == result_id
    assert by_job["job_id"] == job_id
    assert by_job["result_type"] == kind
    assert by_job["metrics"]["funding_complete"] is False
    assert by_job["metrics"]["funding_coverage_pct"] == 0
    assert by_job["metrics"]["out_of_sample"]["total_trades"] == 9
    assert by_job["warnings"] == by_job["config"]["warnings"] == config["warnings"]
    assert by_job["start"] == "2026-01-22"


def test_exact_result_id_has_priority_over_a_job_alias(result_strategy: str) -> None:
    _insert(result_strategy, "bt_collide", "backtest", "{}", '{"total_trades": 13}')
    _insert(result_strategy, "other", "example", '{"job_id": "bt_collide"}', '{"total_trades": 0}')
    assert backtest_api._build_sqlite_backtest_detail("bt_collide")["metrics"]["total_trades"] == 13


@pytest.mark.parametrize(("config", "metrics"), [
    ("[]", "null"), ("null", "[1]"), ('{"job_id":"bt_alias"}', '{"total_trades":"NaN"}'),
    ("{}", '{"total_trades": 1e999}'),
])
def test_damaged_optional_fields_cannot_crash_historical_detail(
    result_strategy: str, config: str, metrics: str,
) -> None:
    _insert(result_strategy, "archived", "backtest", config, metrics)
    detail = backtest_api._build_sqlite_backtest_detail("archived")
    assert detail["metrics"]["total_trades"] == 0
    assert detail["strategy_id"] == result_strategy
    assert detail["symbol"] == "BTC"


def test_offline_chart_creation_does_not_fetch_missing_history(monkeypatch: pytest.MonkeyPatch) -> None:
    from forven.strategies import backtest as bt

    choices: list[bool] = []

    def build(**kwargs: object) -> dict:
        choices.append(kwargs.get("allow_remote_fallback", True))
        return {}

    monkeypatch.setattr(bt, "build_backtest_chart_context", build)
    backtest_api._build_backtest_chart_context_payload(
        result_id="sample", asset="BTC", timeframe="1h", start_date="2026-01-22",
        end_date="2026-04-22", strategy_name="adl", strategy_type="adl",
        strategy_params={}, trades=[], allow_remote_fallback=False,
    )
    assert choices == [False]
