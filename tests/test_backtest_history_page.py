import json

import pytest
from fastapi import HTTPException

from forven import api_core as core
from forven.routers.strategies import backtest_history


def test_full_inventory(forven_db, monkeypatch) -> None:
    monkeypatch.setattr(core, "_fetch_remote_backtest_summaries", lambda **kw: [])
    monkeypatch.setattr(core, "_is_remote_configured", lambda: False)
    monkeypatch.setattr(core, "_chroma_backtest_records", lambda: pytest.fail("unexpected legacy read"))
    with core.get_db() as conn:
        conn.execute("""INSERT INTO strategies
            (id, name, type, symbol, timeframe, params, status, created_at, updated_at)
            VALUES ('S00147','Sample','rsi_momentum','SOL/USDT','1h','{}','gauntlet','2026-01-01','2026-01-01')""")
        conn.executemany("""INSERT INTO backtest_results
            (result_id,strategy_id,result_type,symbol,timeframe,start_date,end_date,metrics_json,config_json,created_at)
            VALUES (?,'S00147','backtest','SOL/USDT','1h','2024-01-01','2025-01-01',?,'{}',?)""",
            ((f"BT-{i:05d}", json.dumps({"total_return_pct": i, "win_rate": 0.4}),
              "2025-01-01" if not i else "2026-01-01") for i in range(5003)))
        core._set_backtest_result_trash(conn, "BT-05002")
        conn.execute("UPDATE backtest_results SET deleted_at='2026-01-01' WHERE result_id='BT-05001'")
    page = backtest_history()
    assert page["total"] == 5001
    assert len(page["items"]) == 50
    assert page["items"][0]["id"] == "BT-05000"
    assert backtest_history(offset=5000)["items"][0]["id"] == "BT-00000"
    assert backtest_history(search="bt-00000")["total"] == 1
    assert backtest_history(search="insufficient data")["total"] == 5001
    assert backtest_history(search="%")["total"] == 0
    assert backtest_history(symbol="SOL/USDT", kind="backtest", direction="asc",
                            sort="return", offset=50)["items"][0]["total_return"] == 50
    assert backtest_history(symbol="BTC")["total"] == 0
    with pytest.raises(HTTPException):
        backtest_history(sort="other")
    monkeypatch.setattr(core, "_fetch_remote_backtest_summaries", lambda **kw: [
        {"id": "BT-00000"}, {"id": "BT-05002"}, {"id": "remote", "symbol": "ETH"}])
    assert backtest_history()["total"] == 5002
    assert backtest_history(symbol="ETH")["items"][0]["id"] == "remote"


def test_remote_result_deleted_while_peer_responds_stays_hidden(forven_db, monkeypatch) -> None:
    monkeypatch.setattr(core, "_chroma_backtest_records", lambda: [])

    def delayed_peer(**kwargs) -> list[dict]:
        with core.get_db() as conn:
            core._set_backtest_result_trash(conn, "retired")
        return [{"id": "retired", "symbol": "ETH"}, {"id": "current", "symbol": "SOL"}]

    monkeypatch.setattr(core, "_fetch_remote_backtest_summaries", delayed_peer)
    page = backtest_history(offset=9999, limit=9999)
    assert page["total"] == 1
    assert page["offset"] == 0
    assert page["symbols"] == ["SOL"]
    assert [row["id"] for row in page["items"]] == ["current"]


def test_unavailable_peer_is_not_empty_history(forven_db, monkeypatch) -> None:
    monkeypatch.setattr(core, "_chroma_backtest_records", lambda: [])
    monkeypatch.setattr(core, "_is_remote_configured", lambda: True)
    monkeypatch.setattr(core, "_fetch_remote_backtest_summaries", lambda **kwargs: [])
    monkeypatch.setattr(core, "_is_remote_backtest_results_available", lambda: False)
    with pytest.raises(HTTPException) as unavailable:
        backtest_history()
    assert unavailable.value.status_code == 503


def test_history_distinguishes_stale_unstamped_and_current_evidence(forven_db, monkeypatch):
    from forven.engine_provenance import BACKTEST_ENGINE_VERSION as version

    monkeypatch.setattr(core, "_fetch_remote_backtest_summaries", lambda **kwargs: [])
    monkeypatch.setattr(core, "_is_remote_configured", lambda: False)
    with core.get_db() as conn:
        conn.execute("""INSERT INTO strategies
            (id, name, type, symbol, timeframe, params, status, created_at, updated_at)
            VALUES ('S00147','Sample','rsi_momentum','SOL/USDT','1h','{}','gauntlet','2026-01-01','2026-01-01')""")
        conn.executemany("""INSERT INTO backtest_results
            (result_id,strategy_id,result_type,symbol,timeframe,start_date,end_date,metrics_json,config_json,created_at)
            VALUES (?,'S00147','backtest','SOL/USDT','1h','2024-01-01','2025-01-01',?,?,'2026-01-01')""", [
            ("old", '{"total_return_pct":-1}', json.dumps({"engine_version": version - 1, "private": "hidden"})),
            ("new", '{"total_return_pct":0,"win_rate":0,"total_trades":0}', json.dumps({"engine_version": version})),
            ("legacy", '{"total_return_pct":"  ","total_trades":"NaN","max_drawdown":"not measured"}', '{}'),
        ])
    page = backtest_history(sort="return", direction="desc")
    assert [x["id"] for x in page["items"]] == ["new", "old", "legacy"]
    assert page["current_engine_version"] == version
    current, old, legacy = page["items"]
    assert current["engine_version"] == version
    assert old["engine_version"] == version - 1
    assert legacy["engine_version"] is None
    assert current["total_return"] == current["win_rate"] == current["total_trades"] == 0
    assert all(legacy[key] is None for key in (
        "total_return", "max_drawdown", "sharpe_ratio", "total_trades", "win_rate", "profit_factor"))
    assert "hidden" not in json.dumps(page)
    assert [x["id"] for x in backtest_history(sort="return", direction="asc")["items"]] == ["old", "new", "legacy"]
    # The unpaged API still serves its historical wire format.
    original = next(item for item in core.get_backtest_results(remote_skip=True) if item["id"] == "legacy")
    assert original["max_drawdown"] == original["total_trades"] == 0


def test_engine_ratios_match_history_display_sort_and_verdict(forven_db, monkeypatch) -> None:
    monkeypatch.setattr(core, "_fetch_remote_backtest_summaries", lambda **kwargs: [
        {"id": "remote", "total_return": 10, "max_drawdown": 9, "annualized_return_pct": 12},
    ])
    monkeypatch.setattr(core, "_is_remote_configured", lambda: False)
    with core.get_db() as conn:
        conn.execute("""INSERT INTO strategies
            (id, name, type, symbol, timeframe, params, status, created_at, updated_at)
            VALUES ('S00147','Sample','rsi_momentum','SOL/USDT','1h','{}','gauntlet','2026-01-01','2026-01-01')""")
        rows = {
            "split": {"scored_window": "split", "total_return_pct": 0.18724, "max_drawdown_pct": 0.02704,
                      "monthly_return_pct": 0.12, "annualized_return_pct": 7.13, "annualized_return_reliable": False},
            "whole": {"scored_window": "whole", "total_return_pct": 1.25, "max_drawdown_pct": 0.6,
                      "annualized_return_pct": 1.55, "annualized_return_reliable": True,
                      "total_trades": 26, "sharpe": 2, "profit_factor": 2},
            "legacy": {"total_return_pct": 0.3, "max_drawdown_pct": 0.5, "annualized_return_pct": 2},
        }
        conn.executemany("""INSERT INTO backtest_results
            (result_id,strategy_id,result_type,symbol,timeframe,start_date,end_date,metrics_json,config_json,created_at)
            VALUES (?,'S00147','backtest','SOL/USDT','1h','2024-01-01','2025-01-01',?,'{}','2026-01-01')""",
            [(key, json.dumps(value)) for key, value in rows.items()])

    def sorted_items(sort: str) -> list[dict]:
        return backtest_history(sort=sort, direction="desc")["items"]

    items = sorted_items("return")
    assert [row["total_return"] for row in items] == pytest.approx([125, 18.724, 10, 0.3])
    assert items[1]["monthly_return_pct"] == pytest.approx(12)
    assert [row["max_drawdown"] for row in sorted_items("drawdown")] == pytest.approx([60, 9, 2.704, 0.5])
    assert [row["annualized_return_pct"] for row in sorted_items("cagr")] == [155, 12, 2, None]
    assert backtest_history(sort="return", direction="desc", limit=1, offset=1)["items"][0]["id"] == "split"
    assert items[0]["verdict"] == "Weak"
    assert [row["id"] for row in backtest_history(search="weak")["items"]] == ["whole"]
    original = next(item for item in core.get_backtest_results(remote_skip=True) if item["id"] == "whole")
    assert original["total_return"] == 1.25


def test_searched_verdict_and_sort_match_displayed_measurements(
    forven_db: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core, "_fetch_remote_backtest_summaries", lambda **kwargs: [])
    monkeypatch.setattr(core, "_is_remote_configured", lambda: False)
    with core.get_db() as conn:
        conn.execute("""INSERT INTO strategies
            (id, name, type, symbol, timeframe, params, status, created_at, updated_at)
            VALUES ('S00147','Sample','rsi_momentum','SOL/USDT','1h','{}','gauntlet','2026-01-01','2026-01-01')""")
        good = {"total_trades": 40, "sharpe": 2, "profit_factor": 2}
        rows = {
            "a": {**good, "total_trades": 0, "trades": 40},
            "b": {**good, "sharpe": 0, "sharpe_ratio": 2},
            "c": {**good, "profit_factor": 0, "pf": 2},
            "d": {**good, "verdict": "", "wfa_verdict": "Custom 123"},
            "e": {**good, "verdict": "   ", "sharpe": "1.20"},
            "f": {**good, "sharpe": True, "sharpe_ratio": 2},
        }
        conn.executemany("""INSERT INTO backtest_results
            (result_id,strategy_id,result_type,symbol,timeframe,start_date,end_date,metrics_json,config_json,created_at)
            VALUES (?,'S00147','backtest','SOL/USDT','1h','2024-01-01','2025-01-01',?,?,'2026-01-01')""",
            [(key, json.dumps(value), json.dumps({"strategy_name": "Mixed"})) for key, value in rows.items()])

    items = backtest_history(sort="sharpe", direction="desc")["items"]
    for label, expected in (("Insufficient Data", ["a"]), ("Weak", ["b", "c", "f"]),
                            ("Custom 123", ["d"]), ("Promising", ["e"])):
        assert sorted(item["id"] for item in items if item["verdict"] == label) == expected
        assert sorted(item["id"] for item in backtest_history(search=label)["items"]) == expected
    assert items[-1]["id"] == "f" and items[-1]["sharpe_ratio"] is None
    assert [item["id"] for item in backtest_history(search="backtest promising")["items"]] == ["e"]


def test_loss_free_profit_factors_match_across_detail_history_search_and_sort(
    forven_db: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core, "_fetch_remote_backtest_summaries", lambda **kwargs: [])
    monkeypatch.setattr(core, "_is_remote_configured", lambda: False)
    rows = {
        "legacy": {"profit_factor": float("inf")},
        "alias": {"pf": float("inf")},
        "marked": {"profit_factor": None, "profit_factor_is_infinite": True},
        "finite": {"profit_factor": 0.8, "profit_factor_is_infinite": "false"},
        "invalid": {"profit_factor": float("-inf")},
        "missing": {"profit_factor": None},
    }
    with core.get_db() as conn:
        conn.execute("""INSERT INTO strategies
            (id, name, type, symbol, timeframe, params, status, created_at, updated_at)
            VALUES ('S00147','Sample','rsi_momentum','SOL/USDT','1h','{}','gauntlet','2026-01-01','2026-01-01')""")
        conn.executemany("""INSERT INTO backtest_results
            (result_id,strategy_id,result_type,symbol,timeframe,start_date,end_date,metrics_json,config_json,created_at)
            VALUES (?,'S00147','backtest','SOL/USDT','1h','2024-01-01','2025-01-01',?,'{}','2026-01-01')""",
            [(key, json.dumps({"total_trades": 40, "sharpe": 2, **values})) for key, values in rows.items()])

    loss_free = {"legacy", "alias", "marked"}
    items = backtest_history(sort="profit_factor", direction="desc")["items"]
    assert {row["id"] for row in items[:3]} == loss_free
    assert items[3]["id"] == "finite"
    assert {row["id"] for row in backtest_history(search="promising")["items"]} == loss_free
    assert {row["id"] for row in backtest_history(search="weak")["items"]} == set(rows) - loss_free
    for row in items:
        key = row["id"]
        metrics = core.get_backtest_result(key, remote_skip=True)["metrics"]
        for payload in [metrics, row]:
            assert payload.get("profit_factor_is_infinite", False) is (key in loss_free)
            assert payload["profit_factor"] == (0.8 if key == "finite" else None)
            assert payload["total_trades"] == 40
            json.dumps(payload, allow_nan=False)
    # Reformatting a legacy measurement is read-only.
    with core.get_db() as conn:
        assert "Infinity" in conn.execute(
            "SELECT metrics_json FROM backtest_results WHERE result_id = 'legacy'"
        ).fetchone()[0]
